"""Removed-pool ephemeral servers through the CLI against the fake fleet."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from cassini.fleet.domain import EPHEMERAL_SELECTOR, POOL_LABEL
from cassini.fleet.fake import FakeProbe, FakeProvider
from cassini.fleet.ports import ProviderError
from tests.fleet_world import IDLE, WITNESS, WITNESS_READS, code, paid_hour_ending, pool, server

SPOT = pool(
    name="spot",
    table="[[pool]]",
    provider="aws",
    profile="test-fleet",
    region="eu-central-1",
    market="spot",
    server_types=("m7a.12xlarge",),
    locations=("eu-central-1a",),
    image="ami-0123456789abcdef0",
    ssh_keys=None,
)


def _orphans(payload: dict) -> list[tuple[str, str | None, str, str, bool]]:
    return [
        (row["provider"], row["pool"], row["server_id"], row["name"], row["listed"])
        for row in payload["anomalies"]
        if row["anomaly"] == "orphaned"
    ]


def test_status_and_reconcile_report_an_orphan_without_probing_or_acting_on_it(world, monkeypatch):
    now = datetime.now(timezone.utc)
    created = paid_hour_ending(now)
    old = now - timedelta(hours=4)
    orphan = server("102", "removed-1", pool="removed", created=created, busy_at=old)
    managed = server("101", "burst-1", created=created, busy_at=old)
    unrelated = server("103", "other-1", pool="other", fleet="builder", created=now)
    # Even a complete idle reading would make this orphan look eligible for
    # deletion under the current pool's policy, if it leaked into that pool.
    readings = {"fleet-burst-1": IDLE, "fleet-removed-1": IDLE}
    world.make(machines=readings, servers=[managed, orphan, unrelated])
    probed = []
    observe = FakeProbe.observe

    def observe_managed(self, machine):
        probed.append(machine.name)
        return observe(self, machine)

    monkeypatch.setattr(FakeProbe, "observe", observe_managed)
    expected = [("hetzner", "removed", "102", "removed-1", True)]

    for command in ("status", "reconcile"):
        shown = " ".join(world.ok(command).stdout.split())
        assert "removed-1 (server 102) in pool removed: orphaned:" in shown
        payload = json.loads(world.ok(command, "--json").stdout)
        assert _orphans(payload) == expected
        rows = payload["machines"] if command == "status" else payload["decisions"]
        assert [row["name"] for row in rows] == ["burst-1"]
        assert all(row["name"] != "removed-1" for row in payload["transitions"])

    assert world.deleted() == []
    assert world.journal() == []
    assert set(world.aliases()) == {"fleet-burst-1"}

    applied = json.loads(world.ok("reconcile", "--apply", "--json").stdout)
    assert _orphans(applied) == expected
    assert [(row["name"], code(row)) for row in applied["decisions"]] == [("burst-1", "done")]
    assert world.deleted() == ["101"]
    assert world.servers()["removed-1"] == orphan
    assert all(row.get("server_id") != "102" for row in world.journal())
    assert "fleet-removed-1" not in world.aliases()
    assert set(probed) == {"burst-1"}


def test_missing_and_empty_pool_labels_are_reported_and_left_alone(world):
    unlabelled = server("102", "pool-tag-missing")
    del unlabelled["labels"][POOL_LABEL]
    empty = server("103", "pool-tag-empty", pool="")
    world.make(servers=[unlabelled, empty])

    for command in (("status",), ("reconcile", "--apply")):
        shown = " ".join(world.ok(*command).stdout.split())
        for resource in (unlabelled, empty):
            assert (
                f"{resource['name']} (server {resource['id']}): orphaned: its cassini.pool label is missing or empty"
                in shown
            )
        payload = json.loads(world.ok(*command, "--json").stdout)
        assert _orphans(payload) == [
            ("hetzner", None, "103", "pool-tag-empty", True),
            ("hetzner", None, "102", "pool-tag-missing", True),
        ]
    assert world.deleted() == []
    assert world.read()["servers"] == [unlabelled, empty]
    assert world.aliases() == {}


def test_scans_use_shared_scopes_once_and_deduplicate_overlapping_scope_results(world, monkeypatch):
    first = world.pool("burst", table="[[pool]]")
    same = world.pool("warm", table="[[pool]]")
    other_token = world.pool("backup", table="[[pool]]", token_file=world.tmp / "other-token")
    world.make(
        first + same + other_token + SPOT,
        servers=[
            server("102", "removed-1", pool="removed"),
            server("102", "retired-1", pool="retired", provider="aws"),
            server("i-already-gone", "gone-1", pool="retired", provider="aws", status="terminated"),
        ],
    )
    # The fake Hetzner scopes see the same records even with different token
    # sources. Count the calls without standing in for their responses.
    broad = []
    list_servers = FakeProvider.list_servers

    def record_listing(self, selector):
        if selector == EPHEMERAL_SELECTOR:
            broad.append(self._pool)
        return list_servers(self, selector)

    monkeypatch.setattr(FakeProvider, "list_servers", record_listing)
    payload = json.loads(world.ok("status", "--json").stdout)
    assert broad == ["burst", "backup", "spot"]
    assert _orphans(payload) == [
        ("hetzner", "removed", "102", "removed-1", True),
        ("aws", "retired", "102", "retired-1", True),
    ]


def test_partial_orphan_scan_failure_keeps_healthy_pool_and_retries_the_shared_scope(world, monkeypatch):
    first = world.pool("burst", table="[[pool]]")
    same = world.pool("warm", table="[[pool]]")
    now = datetime.now(timezone.utc)
    managed = server("101", "burst-1", created=now - timedelta(hours=1), busy_at=now)
    orphan = server("102", "removed-1", pool="removed")
    world.make(first + same, {"fleet-burst-1": IDLE}, [managed, orphan])
    list_servers = FakeProvider.list_servers

    def fail_broad_listing(self, selector):
        if selector == EPHEMERAL_SELECTOR and self._pool == "burst":
            raise ProviderError("wide listing denied")
        return list_servers(self, selector)

    monkeypatch.setattr(FakeProvider, "list_servers", fail_broad_listing)

    for command in (("status",), ("reconcile", "--apply")):
        shown = " ".join(world.ok(*command).stdout.split())
        assert "pool burst: orphan scan failed:" in shown
        assert "wide listing denied" in shown
        payload = json.loads(world.ok(*command, "--json").stdout)
        assert _orphans(payload) == [("hetzner", "removed", "102", "removed-1", True)]
        assert "wide listing denied" in payload["orphan_listing_errors"]["burst"]
        assert all(row["error"] is None for row in payload["pools"])
    assert world.servers()["burst-1"]["labels"]["cassini.phase"] == "active"
    assert world.servers()["removed-1"] == orphan


def test_an_open_journal_record_is_unverified_after_the_last_scope_disappears(world):
    now = datetime.now(timezone.utc)
    managed = server("102", "removed-1", pool="removed", busy_at=now)
    world.make(world.pool("removed"), {"fleet-removed-1": IDLE}, [managed])
    world.ok("reconcile", "--apply")
    journal = world.journal_file.read_bytes()

    # A renamed pool using the same provider credential can still see the
    # instance even though its policy is gone.
    world.config.write_text(world.pool())
    payload = json.loads(world.ok("status", "--json").stdout)
    assert _orphans(payload) == [("hetzner", "removed", "102", "removed-1", True)]

    # With no remaining provider pool, the open journal record can still
    # warn the operator. The missing listing cannot declare a loss or gone.
    world.config.write_text(WITNESS)
    world.update(machines=WITNESS_READS)
    for command in (("status",), ("reconcile", "--apply")):
        shown = " ".join(world.ok(*command).stdout.split())
        assert "current provider state is unverified" in shown
        payload = json.loads(world.ok(*command, "--json").stdout)
        assert _orphans(payload) == [("hetzner", "removed", "102", "removed-1", False)]
        assert payload["transitions"] == []

    assert world.deleted() == []
    assert world.journal_file.read_bytes() == journal


def test_provider_gone_witness_takes_precedence_over_the_open_journal_hint(world):
    now = datetime.now(timezone.utc)
    gone = server("i-11223344", "retired-1", pool="retired", provider="aws", created=now, status="terminated")
    world.make(SPOT, servers=[gone])
    world.seed_journal(
        {
            "entity": "server",
            "event": "adopted",
            "at": now.isoformat(),
            "server_id": gone["id"],
            "server": gone["name"],
            "provider": "aws",
            "pool": "retired",
            "to": "active",
            "reading": {"created_at": now.isoformat(timespec="seconds")},
        }
    )
    payload = json.loads(world.ok("status", "--json").stdout)
    assert _orphans(payload) == []
    assert payload["transitions"] == []
