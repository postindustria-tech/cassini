"""Real disk, SQLite transactions and processes at the local read-side boundary."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from cassini.fleet.domain import CloudServer, Reported
from cassini.fleet.listing_store import LISTING_TTL_S, ListingStore, scope
from cassini.fleet.ports import ProviderError, ProviderRateLimited

SERVER = CloudServer(
    "123",
    "burst-123",
    "ccx63",
    "hel1",
    "running",
    datetime(2026, 12, 9, tzinfo=timezone.utc),
    labels={"cassini.fleet": "ephemeral", "cassini.pool": "burst"},
    reported=Reported.ACTIVE,
    ipv4="192.0.2.1",
    hourly_price_eur=0.5,
    billing_dimensions={"physical": "immutable-generation"},
)


def test_fresh_shared_metadata_roundtrips_every_identity_field_and_is_immutable(tmp_path):
    calls = []
    store = ListingStore(tmp_path / "private", clock=lambda: 100)

    def load():
        calls.append(True)
        return [SERVER]

    assert store.read("account", load) == [SERVER]
    again = ListingStore(tmp_path / "private", clock=lambda: 101).read("account", load)
    assert again == [SERVER] and calls == [True]
    with pytest.raises(TypeError):
        again[0].labels["cassini.fleet"] = "foreign"
    assert (tmp_path / "private").stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in (tmp_path / "private").iterdir())


@pytest.mark.parametrize("later", [100 + LISTING_TTL_S, 99, 100000])
def test_expired_or_future_metadata_is_never_reused_as_capacity(tmp_path, later):
    now = [100.0]
    store = ListingStore(tmp_path / "private", clock=lambda: now[0])
    assert store.read("account", lambda: [SERVER]) == [SERVER]
    now[0] = later

    def fail():
        raise ProviderError("provider unavailable")

    with pytest.raises(ProviderError, match="provider unavailable"):
        store.read("account", fail)
    assert store.read("account", lambda: []) == []


def test_partial_refresh_is_not_committed_after_failure(tmp_path):
    store = ListingStore(tmp_path / "private", clock=lambda: 100)

    def fails():
        raise OSError("interrupted provider response")

    with pytest.raises(OSError):
        store.read("account", fails)
    assert store.read("account", lambda: [SERVER]) == [SERVER]


def test_rate_limit_cooldown_is_shared_without_any_provider_message_or_token(tmp_path):
    now = [100.0]
    store = ListingStore(tmp_path / "private", clock=lambda: now[0])
    calls = []

    def limited():
        calls.append(True)
        raise ProviderRateLimited()

    for _ in range(12):
        with pytest.raises(ProviderRateLimited, match="inventory is unknown"):
            store.read("account", limited)
    assert len(calls) == 1
    store.invalidate("account")
    with pytest.raises(ProviderRateLimited):
        store.read("account", limited)
    assert len(calls) == 1
    assert store.read("other-account", lambda: [SERVER]) == [SERVER]
    now[0] += ProviderRateLimited.COOLDOWN_S
    assert store.read("account", lambda: [SERVER]) == [SERVER]


def test_invalidation_exposes_new_generation_or_deletion_immediately(tmp_path):
    store = ListingStore(tmp_path / "private", clock=lambda: 100)
    assert store.read("account", lambda: [SERVER]) == [SERVER]
    store.invalidate("account")
    fresh = replace(SERVER, id="456", name="burst-456", reported=Reported.GONE)
    assert store.read("account", lambda: [fresh]) == [fresh]
    store.invalidate("account")
    assert store.read("account", lambda: []) == []


def test_slow_provider_cannot_block_a_different_account_or_pool(tmp_path):
    store = ListingStore(tmp_path / "private", clock=lambda: 100)
    started, release = threading.Event(), threading.Event()

    def slow():
        started.set()
        assert release.wait(5)
        return [SERVER]

    with ThreadPoolExecutor(2) as workers:
        pending = workers.submit(store.read, "slow-account", slow)
        try:
            assert started.wait(5)
            assert workers.submit(store.read, "other-account", lambda: []).result(timeout=2) == []
        finally:
            release.set()
        assert pending.result(timeout=5) == [SERVER]


def test_many_cache_hits_close_every_sqlite_connection(tmp_path, monkeypatch):
    real_connect = sqlite3.connect
    connections = []

    class Counted(sqlite3.Connection):
        def close(self):
            super().close()
            connections.append(self)

    def connect(*args, **kwargs):
        return real_connect(*args, **kwargs, factory=Counted)

    monkeypatch.setattr(sqlite3, "connect", connect)
    store = ListingStore(tmp_path / "private", clock=lambda: 100)
    for _ in range(100):
        assert store.read("account", lambda: [SERVER]) == [SERVER]
    assert len(connections) == 100
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")


def test_corrupt_cached_payload_is_refreshed_instead_of_trusted(tmp_path):
    store = ListingStore(tmp_path / "private", clock=lambda: 100)
    store.read("account", lambda: [SERVER])
    with sqlite3.connect(tmp_path / "private" / f"{scope('account')}.sqlite3") as db:
        db.execute("UPDATE listings SET payload=?", ('[{"id": "forged"}]',))
    assert store.read("account", lambda: []) == []


@pytest.mark.parametrize("target", ["directory", "database"])
def test_symlinks_are_refused_without_touching_the_target(tmp_path, target):
    actual = tmp_path / "actual"
    actual.mkdir(mode=0o700)
    directory = tmp_path / "private"
    if target == "directory":
        directory.symlink_to(actual)
    else:
        directory.mkdir(mode=0o700)
        (directory / f"{scope('account')}.sqlite3").symlink_to(actual / "untouched")
    with pytest.raises((OSError, ProviderError)):
        ListingStore(directory).read("account", lambda: [SERVER])
    assert list(actual.iterdir()) == []


def test_twelve_processes_share_one_actual_refresh(tmp_path):
    directory = tmp_path / "private"
    counter = tmp_path / "actual-provider-requests"
    script = """
import os,sys,time
from pathlib import Path
from cassini.fleet.listing_store import ListingStore
store=ListingStore(Path(sys.argv[1]))
def request():
    fd=os.open(sys.argv[2], os.O_WRONLY|os.O_CREAT|os.O_APPEND, 0o600)
    os.write(fd,b"one provider request\\n");os.close(fd)
    time.sleep(.1)
    return []
assert store.read("same-account-and-pool",request)==[]
"""
    children = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(directory), str(counter)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(12)
    ]
    try:
        for child in children:
            out, err = child.communicate(timeout=20)
            assert child.returncode == 0, (out, err)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait()
    assert counter.read_text().splitlines() == ["one provider request"]


def test_process_crash_during_refresh_rolls_back_and_releases_the_transaction(tmp_path):
    script = """
import os,sys
from pathlib import Path
from cassini.fleet.listing_store import ListingStore
def crash(): os._exit(17)
ListingStore(Path(sys.argv[1])).read("same-account",crash)
"""
    child = subprocess.run([sys.executable, "-c", script, str(tmp_path / "private")], timeout=15)
    assert child.returncode == 17
    assert ListingStore(tmp_path / "private").read("same-account", lambda: [SERVER]) == [SERVER]


def test_fresh_rereads_are_never_satisfied_from_the_ordinary_cache(world):
    from dataclasses import replace

    from cassini.fleet import context, inventory
    from cassini.fleet.listing_store import ReadSideListings
    from tests.fleet_world import IDLE, pool, server

    world.make(pool(), {"fleet-burst-123": IDLE}, [server("123", "burst-123")])
    ctx = context.build()
    count = []

    def providers(item):
        made = ctx.providers(item)

        class Counted:
            def list_servers(self, selector):
                count.append(selector)
                return made.list_servers(selector)

        return Counted()

    reads = ReadSideListings(
        ctx.config.pools, providers, lambda pool: "one-account", store=ListingStore(world.path.parent / "private-cache")
    )
    cached = replace(ctx, inventory_cache=reads)
    assert inventory.status(cached, reuse_listings=True).machines
    assert inventory.status(cached, reuse_listings=True).machines
    assert len(count) == 1
    assert inventory.status(cached).machines  # A mutation planner's fresh path.
    # The fresh path uses the raw provider; it does not consult the cache.
    assert len(count) == 1


def test_aws_inventory_is_always_fresh_even_with_a_store(world):
    from cassini.fleet import context
    from cassini.fleet.listing_store import ReadSideListings
    from tests.fleet_world import server
    from tests.test_fleet_routing import SPOT_POOL

    world.make(SPOT_POOL, {}, [server("123", "spot-123", pool="spot", provider="aws")])
    ctx = context.build()
    selected = next(item for item in ctx.config.pools if item.provider.value == "aws")
    calls = []

    def providers(item):
        calls.append(True)
        return ctx.providers(item)

    reads = ReadSideListings(
        ctx.config.pools, providers, lambda _: "not-used", store=ListingStore(world.path.parent / "private-cache")
    )
    assert reads.read(selected) and reads.read(selected)
    assert len(calls) == 2
    assert not (world.path.parent / "private-cache").exists()


def test_loader_finishes_before_mutation_then_its_old_snapshot_cannot_resurface(tmp_path):
    store = ListingStore(tmp_path / "private")
    started, finish = threading.Event(), threading.Event()
    current = [SERVER]

    def old_loader():
        captured = list(current)
        started.set()
        assert finish.wait(5)
        return captured

    def mutate():
        with store.changing("account"):
            current[:] = [replace(SERVER, id="new-generation")]

    with ThreadPoolExecutor(2) as workers:
        reading = workers.submit(store.read, "account", old_loader)
        assert started.wait(5)
        changing = workers.submit(mutate)
        finish.set()
        assert reading.result(timeout=10) == [SERVER]
        changing.result(timeout=10)
    assert store.read("account", lambda: list(current))[0].id == "new-generation"


def test_reader_started_during_mutation_waits_and_only_reads_the_new_generation(tmp_path):
    store = ListingStore(tmp_path / "private")
    store.read("account", lambda: [SERVER])
    started, finish, reader_started, loaded = (threading.Event() for _ in range(4))
    fresh = replace(SERVER, id="new-generation")

    def mutate():
        with store.changing("account"):
            started.set()
            assert finish.wait(5)

    def load():
        loaded.set()
        return [fresh]

    def read():
        reader_started.set()
        return store.read("account", load)

    with ThreadPoolExecutor(2) as workers:
        changing = workers.submit(mutate)
        assert started.wait(5)
        reading = workers.submit(read)
        try:
            assert reader_started.wait(5)
            assert not loaded.is_set()
        finally:
            finish.set()
        changing.result(timeout=10)
        assert reading.result(timeout=10) == [fresh]


def test_process_death_mid_mutation_leaves_no_live_coordination_or_old_cache(tmp_path):
    directory = tmp_path / "private"
    ListingStore(directory).read("account", lambda: [SERVER])
    script = """
import os,sys
from pathlib import Path
from cassini.fleet.listing_store import ListingStore
with ListingStore(Path(sys.argv[1])).changing("account"):
    os._exit(17)
"""
    done = subprocess.run([sys.executable, "-c", script, str(directory)], timeout=15)
    assert done.returncode == 17
    assert ListingStore(directory).read("account", lambda: []) == []


@pytest.mark.parametrize("field", ["reclaimed", "self_off"])
def test_corrupt_boolean_witnesses_are_rejected_after_dataclass_type_discovery(field):
    import json

    from cassini.fleet.listing_store import _decode, _encode

    row = json.loads(_encode([SERVER]))
    row[0][field] = "false"
    with pytest.raises(ValueError, match="invalid cached server witness"):
        _decode(json.dumps(row))
