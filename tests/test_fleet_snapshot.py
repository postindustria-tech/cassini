"""A provider disk snapshot when the copy of an unreachable server fails (cassini-9rx5.16).

A server seen once and then unreachable past its unreachable timeout can
rarely be copied over ssh, so before this it stayed blocked, and billed,
until someone ran `kill --force --no-archive`. Both providers snapshot a
disk without reaching the server, so reconcile now does that instead: it
takes a snapshot labelled with the fleet, the pool, and the server's name
and id, and deletes the server once the snapshot is ready. Retention
deletes the snapshot later.

Every test drives the real `cassini fleet` CLI against a
`CASSINI_FLEET_FAKE` world. FakeProvider writes each snapshot into the
world's `images` and every mutation into `events`, so a test asserts what
the provider holds and in what order it was done.

    unreachable past its timeout, copy fails   snapshot, then delete, status names it
    the snapshot is still being written        the server waits; no second snapshot
    reachable, copy fails                      still blocked, no snapshot
    snapshot past retention                    deleted by reconcile --apply only
    nothing without the fleet label            never snapshotted, never deleted
    the provider fails the snapshot            reported failed; one fresh snapshot
    the retry fails too                        server deleted, results recorded lost
    still being written past 3 hours           reported stuck on every look, exit 1;
                                               the server waits (cassini-2i57.27)
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from tests.fleet_world import IDLE, WITNESS, WITNESS_READS, World, code, paid_hour_ending, pool, server, why
from tests.test_fleet_pools import AWS, UBUNTU_SSM
from tests.test_fleet_reconcile import PERMANENT

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
DAY = timedelta(days=1)
UNREACHABLE = {"unreachable": "ssh: connect to host fleet-burst-1 port 22: timed out"}
COPY_FAILED = "rsync exited 255: ssh: connect to host fleet-burst-1 port 22: timed out"
SNAPSHOT_LABELS = {
    "cassini.fleet": "snapshot",
    "cassini.pool": "burst",
    "cassini.server": "burst-1",
    "cassini.server-id": "101",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _decision(payload: dict, name: str = "burst-1") -> dict:
    return {d["name"]: d for d in payload["decisions"]}[name]


def _fail(name: str = "burst-1", reason: str = COPY_FAILED) -> dict:
    return {"archive": {"fail": {name: reason}}}


def _unreachable_past_timeout(world: World, config: str | None = None, **extra) -> World:
    """burst-1 was last read completely 61 minutes ago, past the pool's
    60-minute unreachable timeout, and its copy fails."""
    now = _now()
    knobs = {**_fail(), **extra}
    return world.make(
        WITNESS + (config if config is not None else pool()),
        {**WITNESS_READS, "fleet-burst-1": UNREACHABLE},
        [server("101", "burst-1", created=now - 5 * HOUR, busy_at=now - 2 * HOUR, seen_at=now - 61 * MINUTE)],
        **knobs,
    )


def _image(id_: str, created: datetime, labels: dict | None = None, **extra) -> dict:
    return {
        "id": id_,
        "description": f"snapshot {id_}",
        "created_at": created.isoformat(),
        "labels": SNAPSHOT_LABELS if labels is None else labels,
        "ready": True,
        **extra,
    }


def _images(world: World) -> dict[str, dict]:
    return {i["id"]: i for i in world.read().get("images", [])}


def _events(world: World) -> list[str]:
    return world.read().get("events", [])


# --- the fallback ---------------------------------------------------------------


def test_an_unreachable_servers_failed_copy_is_snapshotted_then_the_server_deleted(world):
    _unreachable_past_timeout(world)

    result = world.cli("reconcile", "--apply", "--json")
    assert result.exit_code == 0, result.output
    decision = _decision(json.loads(result.stdout))
    assert (decision["verdict"]["rule"], code(decision), decision["archived"]) == ("unreachable", "done", None)
    assert decision["snapshot"]["id"] == "9001"

    assert _events(world) == ["snapshot 101", "delete 101"], "the server went before its snapshot was taken"
    assert world.deleted() == ["101"]
    (snapshot,) = _images(world).values()
    assert snapshot["from_server"] == "101"
    assert snapshot["labels"] == SNAPSHOT_LABELS
    assert "burst-1" in snapshot["description"] and "101" in snapshot["description"]


def test_fleet_status_names_the_snapshot_of_a_deleted_server(world):
    _unreachable_past_timeout(world)
    assert world.cli("reconcile", "--apply").exit_code == 0

    status = world.json("status")
    # The server is gone; the permanent machine that reads is all that is left.
    assert [m["name"] for m in status["machines"]] == ["worker-a-vm"]
    (listed,) = status["snapshots"]
    assert (listed["id"], listed["pool"], listed["server_name"], listed["server_id"], listed["ready"]) == (
        "9001",
        "burst",
        "burst-1",
        "101",
        True,
    )
    created = datetime.fromisoformat(listed["created_at"])
    assert datetime.fromisoformat(listed["verdict"]["due_at"]) == created + 14 * DAY

    text = world.cli("status")
    assert text.exit_code == 0, text.output
    flat = text.stdout.replace("\n", " ")
    assert "9001" in flat and "burst-1" in flat


def test_a_dry_run_takes_no_snapshot(world):
    _unreachable_past_timeout(world)
    payload = world.json("reconcile")
    decision = _decision(payload)
    assert (decision["verdict"]["action"], code(decision), decision["snapshot"]) == ("delete", None, None)
    assert _images(world) == {}
    assert _events(world) == []
    assert world.deleted() == []


def test_a_snapshot_still_being_written_keeps_the_server_and_is_not_taken_twice(world):
    """Hetzner locks a server while its snapshot is written, so the server
    goes only once the snapshot is ready. Waiting is not a failure, so cron
    sees exit 0; the image listing is the only record of the snapshot, so
    the next tick neither copies again nor takes a second one."""
    _unreachable_past_timeout(world, snapshot_ready=False)

    first = world.cli("reconcile", "--apply", "--json")
    assert first.exit_code == 0, first.output
    decision = _decision(json.loads(first.stdout))
    assert code(decision) == "snapshotting"
    assert (decision["snapshot"]["id"], decision["snapshot"]["ready"]) == ("9001", False)
    assert world.deleted() == []

    machine = {m["name"]: m for m in world.json("status")["machines"]}["burst-1"]
    assert (machine["snapshot"]["id"], machine["snapshot"]["ready"]) == ("9001", False)
    assert "9001" in world.cli("status").stdout.replace("\n", " ")

    second = world.cli("reconcile", "--apply", "--json")
    assert second.exit_code == 0, second.output
    assert code(_decision(json.loads(second.stdout))) == "snapshotting"
    assert list(_images(world)) == ["9001"], "a second snapshot of the same server"
    assert _events(world) == ["snapshot 101"]
    assert world.deleted() == []

    raw = world.read()
    raw["images"][0]["ready"] = True
    world.path.write_text(json.dumps(raw))

    third = world.cli("reconcile", "--apply", "--json")
    assert third.exit_code == 0, third.output
    assert code(_decision(json.loads(third.stdout))) == "done"
    assert _events(world) == ["snapshot 101", "delete 101"]
    assert world.deleted() == ["101"]
    assert list(_images(world)) == ["9001"], "the snapshot went with its server"


def test_a_copy_that_completes_needs_no_snapshot(world):
    now = _now()
    world.make(
        WITNESS + pool(),
        {**WITNESS_READS, "fleet-burst-1": UNREACHABLE},
        [server("101", "burst-1", created=now - 5 * HOUR, seen_at=now - 61 * MINUTE)],
    )
    assert world.cli("reconcile", "--apply").exit_code == 0
    assert _events(world) == ["archive 101", "delete 101"]
    assert _images(world) == {}


def test_a_snapshot_older_than_the_last_complete_reading_does_not_cover_the_server(world):
    """A server snapshotted once, then readable again, then unreachable
    again: the old snapshot lacks everything since, so a new one is taken."""
    now = _now()
    old = _image("9001", now - 3 * HOUR)
    _unreachable_past_timeout(world, images=[old])

    assert world.cli("reconcile", "--apply").exit_code == 0
    assert _events(world) == ["snapshot 101", "delete 101"]
    assert set(_images(world)) == {"9001", "9002"}
    assert _images(world)["9002"]["from_server"] == "101"


def test_a_refused_snapshot_keeps_the_server_and_says_both_why(world):
    _unreachable_past_timeout(world, snapshot_fail="image quota exceeded")
    result = world.cli("reconcile", "--apply", "--json")
    assert result.exit_code == 1, result.output
    decision = _decision(json.loads(result.stdout))
    assert COPY_FAILED in why(decision) and "image quota exceeded" in why(decision)
    assert world.deleted() == []
    assert _images(world) == {}


def test_a_pool_whose_snapshots_cannot_be_listed_takes_none(world):
    """Without the listing the fleet cannot know a snapshot exists, and one
    taken every two minutes would pile up; the server stays, reported."""
    _unreachable_past_timeout(world, image_list_errors={"burst": "HTTP 503"})
    result = world.cli("reconcile", "--apply", "--json")
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert "HTTP 503" in payload["snapshot_errors"]["burst"]
    decision = _decision(payload)
    assert code(decision) == "blocked" and "HTTP 503" in decision["blocked"]
    assert world.deleted() == []
    assert _images(world) == {}


def test_an_aws_pools_server_is_snapshotted_by_the_aws_provider(world):
    now = _now()
    spot = server("201", "spot-1", created=now - 5 * HOUR, seen_at=now - 61 * MINUTE, pool="spot")
    spot["provider"] = "aws"
    config = AWS.format(name="spot", market="spot", image=UBUNTU_SSM) + "unreachable_timeout_minutes = 60\n"
    world.make(WITNESS + config, {**WITNESS_READS, "fleet-spot-1": UNREACHABLE}, [spot], **_fail("spot-1"))

    assert world.cli("reconcile", "--apply").exit_code == 0
    (snapshot,) = _images(world).values()
    assert snapshot["provider"] == "aws"
    assert snapshot["labels"] == {
        "cassini.fleet": "snapshot",
        "cassini.pool": "spot",
        "cassini.server": "spot-1",
        "cassini.server-id": "201",
    }
    assert world.deleted() == ["201"]


# --- a failed snapshot (cassini-9rx5.20) --------------------------------------------


def _failed(id_: str, created: datetime) -> dict:
    """A snapshot of burst-1 the provider gave up writing."""
    return _image(id_, created, ready=False, failed=True)


def _set_image(world: World, image_id: str, **fields) -> None:
    """Change one image in the world, as the provider would between ticks."""
    raw = world.read()
    for image in raw["images"]:
        if image["id"] == image_id:
            image.update(fields)
    world.path.write_text(json.dumps(raw))


def test_a_failed_snapshot_is_reported_as_failed_not_as_still_being_written(world):
    _unreachable_past_timeout(world, images=[_failed("9001", _now() - 30 * MINUTE)])

    machine = {m["name"]: m for m in world.json("status")["machines"]}["burst-1"]
    assert (machine["snapshot"]["id"], machine["snapshot"]["state"]) == ("9001", "failed")
    assert (machine["snapshot"]["ready"], machine["snapshot"]["failed"]) == (False, True)
    (listed,) = world.json("status")["snapshots"]
    assert listed["state"] == "failed"

    text = world.cli("status").stdout.replace("\n", " ")
    assert "failed" in text and "still being written" not in text

    plan = _decision(world.json("reconcile"))
    assert plan["snapshot"]["state"] == "failed"
    assert [s["id"] for s in plan["failed_snapshots"]] == ["9001"]


def test_a_failed_snapshot_is_retried_once_with_a_fresh_one(world):
    """The retry copies first, as every deletion does, and takes a fresh
    snapshot when the copy fails again; the failed one stays listed, since
    the listing is the only record that the one retry has been used."""
    _unreachable_past_timeout(world, images=[_failed("9001", _now() - 30 * MINUTE)], snapshot_ready=False)

    result = world.cli("reconcile", "--apply", "--json")
    assert result.exit_code == 0, result.output
    decision = _decision(json.loads(result.stdout))
    assert code(decision) == "snapshot-retried"
    assert code(decision) != "snapshotting"
    assert (decision["snapshot"]["id"], decision["snapshot"]["state"]) == ("9002", "creating")
    assert [s["id"] for s in decision["failed_snapshots"]] == ["9001"]
    assert decision["unpreserved"] is None
    assert _events(world) == ["snapshot 101"]
    assert set(_images(world)) == {"9001", "9002"}
    assert world.deleted() == []

    text = world.cli("reconcile").stdout.replace("\n", " ")
    assert "9001" in text and "failed" in text


def test_a_retried_snapshot_that_is_ready_deletes_the_server(world):
    _unreachable_past_timeout(world, images=[_failed("9001", _now() - 30 * MINUTE)])
    result = world.cli("reconcile", "--apply", "--json")
    assert result.exit_code == 0, result.output
    decision = _decision(json.loads(result.stdout))
    assert (code(decision), decision["snapshot"]["id"], decision["unpreserved"]) == ("done", "9002", None)
    assert _events(world) == ["snapshot 101", "delete 101"]


def test_a_second_failed_snapshot_deletes_the_server_and_records_that_its_results_were_not_preserved(world):
    """Waiting on a dead server would bill it for the whole retention, so
    after the retry fails too the server goes, loudly: the command exits
    nonzero, and the record names both snapshots and the failed copy."""
    now = _now()
    _unreachable_past_timeout(world, images=[_failed("9001", now - 40 * MINUTE), _failed("9002", now - 20 * MINUTE)])

    result = world.cli("reconcile", "--apply", "--json")
    assert result.exit_code == 1, result.output
    decision = _decision(json.loads(result.stdout))
    assert code(decision) == "deleted-unpreserved"
    assert "not preserved" in decision["unpreserved"].lower()
    assert "9001" in decision["unpreserved"] and "9002" in decision["unpreserved"]
    assert COPY_FAILED in decision["unpreserved"]
    assert [s["id"] for s in decision["failed_snapshots"]] == ["9001", "9002"]
    assert _events(world) == ["delete 101"], "a third snapshot was taken, or the server was kept"
    assert world.deleted() == ["101"]
    assert set(_images(world)) == {"9001", "9002"}

    text = world.cli("status").stdout.replace("\n", " ")
    assert "9001" in text and "9002" in text and "failed" in text


def test_the_loud_deletion_is_in_the_text_output_too(world):
    now = _now()
    _unreachable_past_timeout(world, images=[_failed("9001", now - 40 * MINUTE), _failed("9002", now - 20 * MINUTE)])
    result = world.cli("reconcile", "--apply")
    assert result.exit_code == 1, result.output
    flat = result.stdout.replace("\n", " ")
    assert "burst-1" in flat and "not preserved" in flat.lower()


def test_a_dry_run_says_the_server_goes_without_its_results_and_deletes_nothing(world):
    now = _now()
    _unreachable_past_timeout(world, images=[_failed("9001", now - 40 * MINUTE), _failed("9002", now - 20 * MINUTE)])
    plan = world.cli("reconcile")
    assert "not preserved" in plan.stdout.replace("\n", " ").lower()
    assert world.deleted() == [] and _events(world) == []


def test_a_copy_that_completes_after_both_snapshots_failed_preserves_the_results(world):
    now = _now()
    world.make(
        WITNESS + pool(),
        {**WITNESS_READS, "fleet-burst-1": UNREACHABLE},
        [server("101", "burst-1", created=now - 5 * HOUR, seen_at=now - 61 * MINUTE)],
        images=[_failed("9001", now - 40 * MINUTE), _failed("9002", now - 20 * MINUTE)],
    )
    result = world.cli("reconcile", "--apply", "--json")
    assert result.exit_code == 0, result.output
    decision = _decision(json.loads(result.stdout))
    assert (code(decision), decision["unpreserved"]) == ("done", None)
    assert _events(world) == ["archive 101", "delete 101"]


def test_a_failed_snapshot_from_before_the_last_complete_reading_uses_no_retry(world):
    """A snapshot older than the server's seen-at is of another outage, so
    it neither covers the server nor counts against its one retry."""
    now = _now()
    _unreachable_past_timeout(
        world, images=[_failed("9001", now - 3 * HOUR), _failed("9002", now - 20 * MINUTE)], snapshot_ready=False
    )
    result = world.cli("reconcile", "--apply", "--json")
    assert result.exit_code == 0, result.output
    decision = _decision(json.loads(result.stdout))
    assert code(decision) == "snapshot-retried"
    assert [s["id"] for s in decision["failed_snapshots"]] == ["9002"]
    assert world.deleted() == []


def test_a_snapshot_still_written_three_hours_after_it_was_taken_is_reported_stuck_on_every_look(world):
    """cassini-2i57.27: a snapshot being written had no deadline, so a
    server could wait on one for ever and no look said so. Its deadline is
    3 hours after it was taken, and its exit is a report: every look names
    it stuck and exits 1. Nothing is deleted on it, and the server that
    waits for it is kept, since its results are on that disk and nowhere
    else; a large first EBS snapshot can take over an hour. A failed one
    beside it does not hurry the server."""
    now = _now()
    world.make(
        WITNESS + pool(),
        {**WITNESS_READS, "fleet-burst-1": UNREACHABLE},
        [server("101", "burst-1", created=now - 4 * DAY, seen_at=now - 3 * DAY)],
        images=[_failed("9001", now - 2 * DAY - HOUR), _image("9002", now - 2 * DAY, ready=False)],
        **_fail(),
    )
    for _ in range(2):
        result = world.cli("reconcile", "--apply", "--json")
        assert result.exit_code == 1, result.output
        payload = json.loads(result.stdout)
        decision = _decision(payload)
        assert (code(decision), decision["snapshot"]["id"]) == ("snapshotting", "9002")
        assert decision["snapshot"]["stuck"] is True
        listed = {s["id"]: s for s in payload["snapshots"]}
        assert (listed["9002"]["stuck"], listed["9001"]["stuck"]) == (True, False)
        taken = datetime.fromisoformat(listed["9002"]["created_at"])
        assert datetime.fromisoformat(listed["9002"]["stuck_at"]) == taken + 3 * HOUR
    assert world.deleted() == []
    assert _events(world) == []

    plan = world.cli("reconcile")
    assert plan.exit_code == 1, plan.output
    flat = plan.stdout.replace("\n", " ")
    assert "snapshot 9002" in flat and "stuck" in flat
    status = {s["id"]: s for s in world.json("status")["snapshots"]}
    assert (status["9002"]["stuck"], status["9001"]["stuck"]) == (True, False)
    status_text = world.cli("status")
    # Status reports it and exits 0: only reconcile exits 1 on a stuck write.
    assert status_text.exit_code == 0, status_text.output
    shown = status_text.stdout.replace("\n", " ")
    assert "9002" in shown and "stuck" in shown
    assert world.deleted() == [] and _events(world) == []


def test_a_snapshot_written_for_less_than_three_hours_is_not_stuck(world):
    now = _now()
    world.make(
        WITNESS + pool(),
        {**WITNESS_READS, "fleet-burst-1": UNREACHABLE},
        [server("101", "burst-1", created=now - 5 * HOUR, seen_at=now - 4 * HOUR)],
        images=[_image("9001", now - 3 * HOUR + MINUTE, ready=False)],
        **_fail(),
    )
    result = world.cli("reconcile", "--apply", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert code(_decision(payload)) == "snapshotting"
    [listed] = payload["snapshots"]
    assert listed["stuck"] is False and listed["stuck_at"] is not None
    assert "stuck" not in world.cli("reconcile").stdout


def test_snapshot_retry_and_loud_deletion_over_successive_ticks(world):
    """The whole sequence, the provider failing each snapshot between
    ticks: snapshot, failed and retried, failed again and deleted."""
    _unreachable_past_timeout(world, snapshot_ready=False)

    first = _decision(json.loads(world.cli("reconcile", "--apply", "--json").stdout))
    assert (code(first), first["snapshot"]["id"]) == ("snapshotting", "9001")
    _set_image(world, "9001", failed=True)

    second = world.cli("reconcile", "--apply", "--json")
    assert second.exit_code == 0, second.output
    retried = _decision(json.loads(second.stdout))
    assert (code(retried), retried["snapshot"]["id"]) == ("snapshot-retried", "9002")
    _set_image(world, "9002", failed=True)

    third = world.cli("reconcile", "--apply", "--json")
    assert third.exit_code == 1, third.output
    assert code(_decision(json.loads(third.stdout))) == "deleted-unpreserved"
    assert _events(world) == ["snapshot 101", "snapshot 101", "delete 101"]
    assert world.deleted() == ["101"]


def test_failed_snapshots_are_deleted_by_retention_like_any_other(world):
    world.make(pool(), {}, [], images=[_failed("9001", _now() - 15 * DAY)])
    assert world.cli("reconcile", "--apply").exit_code == 0
    assert _events(world) == ["delete-image 9001"]


# --- what still blocks ------------------------------------------------------------


def test_a_reachable_servers_failed_copy_still_blocks_and_takes_no_snapshot(world):
    """Idle past its idle timeout and readable: its copy can be retried, so
    the fallback is not for it."""
    now = _now()
    world.make(
        pool(),
        {"fleet-burst-1": IDLE},
        [server("101", "burst-1", created=paid_hour_ending(now), busy_at=now - 3 * HOUR, seen_at=now - 2 * MINUTE)],
        **_fail(),
    )
    result = world.cli("reconcile", "--apply", "--json")
    assert result.exit_code == 1, result.output
    decision = _decision(json.loads(result.stdout))
    assert (decision["verdict"]["rule"], decision["snapshot"]) == ("idle", None)
    assert code(decision) == "blocked" and COPY_FAILED in decision["blocked"]
    assert world.deleted() == []
    assert _images(world) == {}
    assert not any(e.startswith("snapshot") for e in _events(world))


def test_an_unreachable_server_inside_its_timeout_is_not_snapshotted(world):
    now = _now()
    world.make(
        WITNESS + pool(),
        {**WITNESS_READS, "fleet-burst-1": UNREACHABLE},
        [server("101", "burst-1", created=now - 5 * HOUR, seen_at=now - 30 * MINUTE)],
        **_fail(),
    )
    assert world.cli("reconcile", "--apply").exit_code == 0
    assert _images(world) == {}
    assert world.deleted() == []


# --- retention --------------------------------------------------------------------


def test_a_snapshot_past_retention_is_deleted_by_reconcile_apply_only(world):
    now = _now()
    world.make(pool(), {}, [], images=[_image("9001", now - 15 * DAY), _image("9002", now - 13 * DAY)])

    plan = world.json("reconcile")
    snapshots = {s["id"]: s for s in plan["snapshots"]}
    assert (snapshots["9001"]["verdict"]["action"], snapshots["9001"]["verdict"]["rule"]) == (
        "delete",
        "snapshot-retention",
    )
    assert snapshots["9002"]["verdict"]["action"] == "keep"
    # The JSON carries whole seconds.
    assert datetime.fromisoformat(snapshots["9002"]["verdict"]["due_at"]) == (now - 13 * DAY + 14 * DAY).replace(
        microsecond=0
    )
    assert set(_images(world)) == {"9001", "9002"}, "a dry run deleted a snapshot"

    result = world.cli("reconcile", "--apply", "--json")
    assert result.exit_code == 0, result.output
    applied = {s["id"]: s for s in json.loads(result.stdout)["snapshots"]}
    assert code(applied["9001"]) == "done"
    assert _events(world) == ["delete-image 9001"]
    assert set(_images(world)) == {"9002"}


def test_the_pool_sets_how_long_its_snapshots_are_kept(world):
    now = _now()
    world.make(pool() + "snapshot_retention_days = 1\n", {}, [], images=[_image("9001", now - 25 * HOUR)])
    assert world.json("status")["pools"][0]["snapshot_retention_s"] == 86400
    assert world.cli("reconcile", "--apply").exit_code == 0
    assert _images(world) == {}


def test_the_default_retention_is_fourteen_days(world):
    world.make(pool(), {}, [])
    assert world.json("status")["pools"][0]["snapshot_retention_s"] == 14 * 86400


@pytest.mark.parametrize("value", ["0", '"14"', "true", "1.5"], ids=["zero", "text", "bool", "fraction"])
def test_an_invalid_retention_is_a_configuration_error(world, value):
    world.make(pool() + f"snapshot_retention_days = {value}\n", {}, [])
    result = world.cli("status")
    assert result.exit_code == 2
    assert "snapshot_retention_days" in result.stderr


# --- what the fleet does not own ----------------------------------------------------


def test_nothing_without_the_fleet_label_is_snapshotted_or_deleted(world):
    """Servers without cassini.fleet=ephemeral, unreachable for a month with
    a failing copy, and images without cassini.fleet=snapshot of a
    configured pool, older than any retention: none is touched. Only the
    fleet's own snapshot past retention goes."""
    now = _now()
    month = 30 * DAY
    images = [
        _image("9001", now - month),
        _image("9002", now - month, {"cassini.fleet": "image", "cassini.pool": "burst"}),
        _image("9003", now - month, {}),
        _image("9004", now - month, {**SNAPSHOT_LABELS, "cassini.pool": "elsewhere"}),
        _image("9005", now - month, {"cassini.pool": "burst", "cassini.server": "burst-1"}),
    ]
    world.make(
        PERMANENT + pool(),
        {"worker-a-vm": IDLE, "fleet-dolt-backup": UNREACHABLE, "fleet-burst-9": UNREACHABLE},
        [
            server("102", "dolt-backup", created=now - month, seen_at=now - month, fleet="none"),
            server("103", "burst-9", created=now - month, seen_at=now - month, fleet="manual"),
        ],
        images=images,
        archive={"fail": {"dolt-backup": COPY_FAILED, "burst-9": COPY_FAILED}},
    )
    assert world.cli("reconcile", "--apply").exit_code == 0
    assert world.deleted() == []
    assert not any(e.startswith("snapshot") for e in _events(world))
    assert set(_images(world)) == {"9002", "9003", "9004", "9005"}
    assert _events(world) == ["delete-image 9001"]
