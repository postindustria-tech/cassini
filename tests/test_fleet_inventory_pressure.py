"""Placement does not turn twelve waiting callers into twelve heartbeat writers."""

from datetime import datetime, timedelta, timezone

from cassini import main
from cassini.fleet import fake, placement, reconcile, service
from tests.fleet_world import busy, pool, server, stamp


def test_waiting_look_preserves_a_recent_provider_heartbeat(world, monkeypatch):
    now = datetime.now(timezone.utc)
    world.make(
        pool(max_servers=3),
        {f"fleet-burst-{n}": busy(2) for n in (1, 2, 3)},
        [
            server(str(n), f"burst-{n}", created=now - timedelta(hours=2), seen_at=now - timedelta(seconds=1))
            for n in (1, 2, 3)
        ],
    )
    writes = []
    original = fake.FakeProvider.set_labels

    def counted(self, server_id, labels):
        writes.append(server_id)
        return original(self, server_id, labels)

    monkeypatch.setattr(fake.FakeProvider, "set_labels", counted)
    for index in range(12):
        look = service.place(now=now + timedelta(seconds=index + 1))
        assert look.chosen is None
        assert reconcile.stamp_placement(look) == ()
    assert writes == []
    assert all(s["labels"]["cassini.seen-at"] == stamp(now - timedelta(seconds=1)) for s in world.servers().values())


def test_failed_provider_inventory_is_not_announced_as_confirmed_full(world, monkeypatch, capsys):
    world.make(pool(), {}, [])

    def unavailable(self, selector):
        raise RuntimeError("provider rate limit")

    monkeypatch.setattr(fake.FakeProvider, "list_servers", unavailable)
    look = service.place()
    main._note_placement(placement.Waiting(look, remaining_s=60, pause_s=60), set())
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "fleet capacity is unknown" in output
    assert "no machine has room for a full run" not in output
