"""Actual result copies for the two archive failures in cassini-w3wz."""

from __future__ import annotations

import json
import os
import socket
import tempfile
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from cassini import manifest, model, sync
from cassini.fleet import archive, context, inventory, reconcile, render, wire
from cassini.fleet.domain import Kind
from cassini.fleet.ports import ArchiveFailed
from tests.fleet_world import IDLE, World, paid_hour_ending, server
from tests.test_completed_run_ingestion import NOW, WORKER, seed, store
from tests.test_completed_run_ingestion import disks as disks


def _roots(disks: Path, alias: str) -> None:
    for root in (model.RUN_ROOT, model.SLICE_ROOT):
        (disks / alias / root.lstrip("/")).mkdir(parents=True, exist_ok=True)


def _world(tmp_path, monkeypatch, worker):
    world = World(tmp_path, monkeypatch)
    world.make(
        f'results_archive_root = "{tmp_path / "central"}"\n' + world.pool(),
        machines={worker.ssh_alias: IDLE},
        servers=[
            server(
                "101",
                worker.name,
                created=paid_hour_ending(NOW),
                busy_at=NOW - timedelta(hours=3),
                seen_at=NOW - timedelta(minutes=2),
            )
        ],
    )
    ctx = replace(context.build(), archiver=lambda path: archive.RsyncArchiver(Path(path)))
    return world, ctx


def test_stale_provisional_is_preserved_without_becoming_a_final_verdict(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    source, record = seed(disks, worker=worker, finalized=False)
    record = replace(record, exit_code=1, executed=None)
    manifest.write(str(source), record)
    original = (source / manifest.MANIFEST_NAME).read_bytes()
    world, ctx = _world(tmp_path, monkeypatch, worker)

    done = reconcile.reconcile(context=ctx, now=NOW, apply=True)

    assert world.deleted() == ["101"], done
    preserved = next((tmp_path / "central").glob("burst-1-101-preserved-*"))
    complete = json.loads((preserved / archive.COMPLETE_FILE).read_text())
    assert complete["preservation_only"] is True
    assert complete["inventory"]
    copied = preserved / Path(model.RUN_ROOT).name / record.wid
    assert (copied / manifest.MANIFEST_NAME).read_bytes() == original
    assert (copied / "test-results" / record.results_dirs[0] / "report.json").read_bytes() == b'{"passed":1}'
    assert manifest.read_own(str(copied), record.run_id).finalized is False
    assert archive.find_run((tmp_path / "central",), record.wid, record.run_id) is None
    assert list((tmp_path / "central/.ingested").glob("*.json")) == []


def _socket(path: Path) -> None:
    # Bind under a short owned path, then rename: sockaddr_un cannot hold a
    # long pytest result path, even though a filesystem socket entry can.
    with tempfile.TemporaryDirectory(prefix="cw3-", dir="/tmp") as short:
        with socket.socket(socket.AF_UNIX) as endpoint:
            endpoint.bind(str(Path(short) / "s"))
            os.rename(Path(short) / "s", path)


def test_nonregular_test_artifacts_are_accounted_without_following_them(disks, tmp_path):
    workdir, record = seed(disks)
    reports = workdir / "test-results" / record.results_dirs[0]
    outside = tmp_path / "outside-secret"
    outside.write_bytes(b"not a result and must not be copied")
    (reports / ".githooks").symlink_to(outside)
    _socket(reports / "git.sock")
    central = store(tmp_path)

    assert central.ingest(WORKER, NOW) == (record.run_id,)

    found = archive.find_run((tmp_path / "central",), record.wid, record.run_id)
    assert found is not None
    copied = found.path / "test-results" / record.results_dirs[0]
    assert (copied / "report.json").read_bytes() == b'{"passed":1}'
    assert not (copied / ".githooks").exists()
    assert not (copied / "git.sock").exists()
    entry = next(tmp_path.joinpath("central").glob("run-*"))
    complete = json.loads((entry / archive.COMPLETE_FILE).read_text())
    artifacts = complete["nonregular_artifacts"]
    assert {item["kind"] for item in artifacts} == {"symlink", "socket"}
    link = next(item for item in artifacts if item["kind"] == "symlink")
    assert link["path"] == f"test-results/{record.results_dirs[0]}/.githooks"
    assert link["target"] == str(outside)
    receipt = next((tmp_path / "central/.ingested").glob("*.json"))
    assert json.loads(receipt.read_text())["nonregular_artifacts"] == artifacts
    assert (reports / ".githooks").is_symlink()
    assert (reports / "git.sock").exists()
    assert central.ingest(WORKER, NOW) == ()


def test_nonregular_reports_do_not_keep_an_idle_worker_alive(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    source, record = seed(disks, worker=worker)
    reports = source / "test-results" / record.results_dirs[0]
    (reports / ".githooks").symlink_to("../../outside-the-results")
    _socket(reports / "git.sock")
    world, ctx = _world(tmp_path, monkeypatch, worker)

    done = reconcile.reconcile(context=ctx, now=NOW, apply=True)

    assert not done.failed, done
    assert world.deleted() == ["101"]
    assert any(
        (path / archive.COMPLETE_FILE).exists() for path in (tmp_path / "central").glob("burst-1-101-preserved-*")
    )
    found = archive.find_run((tmp_path / "central",), record.wid, record.run_id)
    assert found and (found.path / "test-results" / record.results_dirs[0] / "report.json").exists()


def test_failed_regular_transfer_still_refuses_retirement_and_is_visible_in_status(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    seed(disks, worker=worker)
    world, ctx = _world(tmp_path, monkeypatch, worker)
    copy = sync.rsync_pull_tree

    def incomplete(*args, **kwargs):
        assert copy(*args, **kwargs) is None
        return "regular results transfer failed: disk full"

    monkeypatch.setattr(sync, "rsync_pull_tree", incomplete)
    done = reconcile.reconcile(context=ctx, now=NOW, apply=True)
    assert done.failed and world.deleted() == []
    history = ctx.journal.history()
    failures = [line for line in history if line.get("event") == "result" and line.get("verb") == "delete"]
    assert failures[-1]["outcome"] == "failed"
    assert "disk full" in failures[-1]["reading"]["why"]
    fleet = inventory.status(ctx, now=NOW)
    snapshots = reconcile.list_snapshots(fleet)
    compared, journal_error = reconcile.look(fleet)
    shown = wire.status(fleet, snapshots, compared, journal_error)
    assert shown["deletion_history_error"] is None
    assert "disk full" in shown["machines"][0]["blocked"]
    assert "overdue since" in shown["machines"][0]["blocked"]
    said = render.status(fleet, snapshots, compared, journal_error)
    assert any("disk full" in str(line) for line in said.out)


def test_changed_regular_artifacts_never_get_an_archive_receipt(disks, tmp_path, monkeypatch):
    source, record = seed(disks)
    report = source / "test-results" / record.results_dirs[0] / "report.json"
    copy = sync.rsync_pull_tree

    def changing(*args, **kwargs):
        assert copy(*args, **kwargs) is None
        old = report.stat()
        report.write_text('{"passed":2}')
        os.utime(report, ns=(old.st_atime_ns, old.st_mtime_ns + 1))
        return None

    central = store(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(sync, "rsync_pull_tree", changing)
        with pytest.raises(ArchiveFailed, match="inventory changed"):
            central.ingest(WORKER, NOW)
    assert central.entries() == ()
    assert list((tmp_path / "central/.ingested").glob("*.json")) == []
    assert central.ingest(WORKER, NOW) == (record.run_id,)


def test_declared_results_symlink_cannot_escape_the_worker_tree(disks, tmp_path):
    source, record = seed(disks)
    reports = source / "test-results" / record.results_dirs[0]
    (reports / "report.json").unlink()
    reports.rmdir()
    outside = tmp_path / "private-directory"
    outside.mkdir()
    (outside / "secret").write_text("not a test result")
    reports.symlink_to(outside, target_is_directory=True)
    central = store(tmp_path)
    with pytest.raises(ArchiveFailed):
        central.ingest(WORKER, NOW)
    assert central.entries() == ()


def test_manifestless_result_files_are_preserved_before_retirement(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    source = disks / worker.ssh_alias / model.RUN_ROOT.lstrip("/") / "orphan"
    reports = source / "test-results" / "crashed-before-manifest"
    reports.mkdir(parents=True)
    (reports / "result.xml").write_bytes(b"recoverable orphan results")
    (source / ".cassini-supervisor-orphan.log").write_bytes(b"producer died before manifest")
    (source / "private-source.py").write_bytes(b"source should not be archived")
    world, ctx = _world(tmp_path, monkeypatch, worker)

    done = reconcile.reconcile(context=ctx, now=NOW, apply=True)

    assert world.deleted() == ["101"], done
    envelope = next((tmp_path / "central").glob("burst-1-101-preserved-*"))
    preserved = envelope / Path(model.RUN_ROOT).name / "orphan"
    assert (preserved / "test-results/crashed-before-manifest/result.xml").read_bytes() == b"recoverable orphan results"
    assert (preserved / ".cassini-supervisor-orphan.log").read_bytes() == b"producer died before manifest"
    assert not (preserved / "private-source.py").exists()
    assert not (preserved / manifest.MANIFEST_NAME).exists()


def test_final_retry_preserves_new_raw_bytes_even_when_manifest_and_mtime_are_unchanged(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    source, record = seed(disks, worker=worker, finalized=False)
    _, ctx = _world(tmp_path, monkeypatch, worker)
    exact = inventory.status(ctx, now=NOW).machines[0].machine
    central = store(tmp_path)
    central.ingest(exact, NOW, final=True)
    original_manifest = (source / manifest.MANIFEST_NAME).read_bytes()
    report = source / "test-results" / record.results_dirs[0] / "report.json"
    previous = report.stat()
    report.write_bytes(b'{"passed":2}')
    os.utime(report, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    (source / record.log_path).write_bytes(b"more recoverable diagnostics after first attempt\n")

    central.ingest(exact, NOW + timedelta(minutes=2), final=True)

    preserved = Path(central.preservation_location(exact)) / Path(model.RUN_ROOT).name / record.wid
    assert (preserved / "test-results" / record.results_dirs[0] / "report.json").read_bytes() == b'{"passed":2}'
    assert (preserved / record.log_path).read_bytes() == b"more recoverable diagnostics after first attempt\n"
    assert (preserved / manifest.MANIFEST_NAME).read_bytes() == original_manifest
    assert archive.find_run((tmp_path / "central",), record.wid, record.run_id) is None


def test_changed_bytes_with_restored_mtime_cannot_authorize_deletion(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    source, record = seed(disks, worker=worker, finalized=False)
    world, ctx = _world(tmp_path, monkeypatch, worker)
    report = source / "test-results" / record.results_dirs[0] / "report.json"
    copy = sync.rsync_pull_tree
    changed = False

    def change_after_copy(*args, **kwargs):
        nonlocal changed
        error = copy(*args, **kwargs)
        if not changed:
            changed = True
            info = report.stat()
            report.write_bytes(b'{"passed":2}')
            os.utime(report, ns=(info.st_atime_ns, info.st_mtime_ns))
        return error

    with monkeypatch.context() as patch:
        patch.setattr(sync, "rsync_pull_tree", change_after_copy)
        failed = reconcile.reconcile(context=ctx, now=NOW, apply=True)
    assert failed.failed and world.deleted() == []
    dest = next((tmp_path / "central").glob("burst-1-101-preserved-*"))
    assert not (dest / archive.COMPLETE_FILE).exists()
    assert "changed during final preservation" in (dest / archive.FAILURE_FILE).read_text()
    done = reconcile.reconcile(context=ctx, now=NOW + timedelta(minutes=2), apply=True)
    assert world.deleted() == ["101"], done


def test_snapshot_never_follows_a_directory_swapped_to_a_link(tmp_path, monkeypatch):
    from cassini.fleet import completed_inventory

    source = tmp_path / "worker"
    nested = source / "test-results/declared/nested"
    nested.mkdir(parents=True)
    (nested / "report").write_bytes(b"owned result")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_bytes(b"never inventory or copy this")
    snapshot = tmp_path / "private-snapshot"
    snapshot.mkdir(mode=0o700)
    original_open = os.open
    swapped = False

    def swap_before_open(name, flags, *args, **kwargs):
        nonlocal swapped
        if name == "nested" and not swapped:
            swapped = True
            nested.rename(nested.with_name("moved"))
            nested.symlink_to(outside, target_is_directory=True)
        return original_open(name, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(completed_inventory.os, "open", swap_before_open)
        with pytest.raises(OSError):
            completed_inventory.artifacts(source, {"results_dirs": ["declared"]}, [], snapshot)
    assert swapped
    assert not list(snapshot.rglob("secret"))


def test_private_snapshot_is_not_redirected_by_later_source_parent_replacement(disks, tmp_path, monkeypatch):
    source, record = seed(disks)
    nested = source / "test-results" / record.results_dirs[0]
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_bytes(b"not a result")
    copy = sync.rsync_pull_tree

    def replace_before_transport(*args, **kwargs):
        assert "/cassini-results-" in args[1]
        nested.rename(nested.with_name("moved"))
        nested.symlink_to(outside, target_is_directory=True)
        assert copy(*args, **kwargs) is None
        copied = Path(args[2]) / record.wid / "test-results" / record.results_dirs[0]
        assert (copied / "report.json").read_bytes() == b'{"passed":1}'
        assert not (copied / "secret").exists()
        return None

    with monkeypatch.context() as patch:
        patch.setattr(sync, "rsync_pull_tree", replace_before_transport)
        with pytest.raises(ArchiveFailed):
            store(tmp_path).ingest(WORKER, NOW)
    assert not list(tmp_path.joinpath("central").glob("run-*"))


def _deletion_failure(server_id="101", **changes):
    return {
        "entity": "server",
        "verb": "delete",
        "event": "result",
        "provider": "hetzner",
        "pool": "burst",
        "server_id": server_id,
        "outcome": "failed",
        "at": NOW.isoformat(),
        "reading": {"why": "archive disk full"},
        **changes,
    }


def test_rotated_deletion_failure_is_shown_even_when_current_journal_is_empty(tmp_path, monkeypatch):
    from cassini.fleet.journal import JsonlJournal

    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _, ctx = _world(tmp_path, monkeypatch, worker)
    path = tmp_path / "history/fleet-journal.jsonl"
    path.parent.mkdir()
    rotated = path.with_name("fleet-journal.20261201T000000Z.jsonl")
    rotated.write_text(json.dumps(_deletion_failure()) + "\n")
    path.write_text("")
    ctx = replace(ctx, journal=JsonlJournal(path))
    fleet = inventory.status(ctx, now=NOW)
    shown, error = reconcile.status_decisions(fleet, reconcile.list_snapshots(fleet))
    assert error is None
    assert "archive disk full" in shown[0].blocked


@pytest.mark.parametrize("field", ["provider", "pool", "server_id"])
@pytest.mark.parametrize("bad", [[], {}])
def test_remote_malformed_deletion_identity_does_not_crash_status(tmp_path, monkeypatch, field, bad):
    from cassini.fleet import controller

    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _, ctx = _world(tmp_path, monkeypatch, worker)
    ctx = replace(ctx, remote_controller="controller")
    records = (_deletion_failure(**{field: bad}), _deletion_failure())
    monkeypatch.setattr(controller, "history", lambda host: (records, 0))
    fleet = inventory.status(ctx, now=NOW)
    shown, error = reconcile.status_decisions(fleet, reconcile.list_snapshots(fleet))
    assert "archive disk full" in shown[0].blocked
    assert "1 malformed" in error


@pytest.mark.parametrize("later", [_deletion_failure("old-instance"), _deletion_failure(outcome="done")])
def test_old_or_superseded_failure_is_not_attached_to_current_deletion(tmp_path, monkeypatch, later):
    from cassini.fleet import controller

    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _, ctx = _world(tmp_path, monkeypatch, worker)
    ctx = replace(ctx, remote_controller="controller")
    records = (later,) if later["server_id"] != "101" else (_deletion_failure(), later)
    monkeypatch.setattr(controller, "history", lambda host: (records, 0))
    fleet = inventory.status(ctx, now=NOW)
    shown, error = reconcile.status_decisions(fleet, reconcile.list_snapshots(fleet))
    assert error is None
    assert shown[0].blocked is None


def test_undurable_preservation_cannot_authorize_deletion(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    seed(disks, worker=worker, finalized=False)
    world, ctx = _world(tmp_path, monkeypatch, worker)

    def no_space(_path):
        raise OSError("fsync failed: no space")

    with monkeypatch.context() as patch:
        patch.setattr(archive, "_sync_tree", no_space)
        failed = reconcile.reconcile(context=ctx, now=NOW, apply=True)
    assert failed.failed and world.deleted() == []
    dest = next((tmp_path / "central").glob("burst-1-101-preserved-*"))
    assert not (dest / archive.COMPLETE_FILE).exists()
    assert "no space" in (dest / archive.FAILURE_FILE).read_text()
    done = reconcile.reconcile(context=ctx, now=NOW + timedelta(minutes=2), apply=True)
    assert world.deleted() == ["101"], done


def test_private_snapshot_is_0700_and_removed_after_transfer_failure(disks, tmp_path, monkeypatch):
    seed(disks)
    snapshots = []

    def refuse(_host, source, _local, **_kwargs):
        stage = Path(source).parent
        snapshots.append(stage)
        assert stage.is_dir()
        assert stage.stat().st_mode & 0o777 == 0o700
        assert stage.stat().st_uid == os.geteuid()
        return "transfer refused"

    with monkeypatch.context() as patch:
        patch.setattr(sync, "rsync_pull_tree", refuse)
        with pytest.raises(ArchiveFailed, match="transfer refused"):
            store(tmp_path).ingest(WORKER, NOW)
    assert snapshots and all(not path.exists() for path in snapshots)


def test_completed_run_retention_neither_grades_nor_prunes_raw_records(disks, tmp_path, monkeypatch):
    from cassini.fleet import run_retention

    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    source, record = seed(disks, worker=worker, finalized=False)
    _, ctx = _world(tmp_path, monkeypatch, worker)
    exact = inventory.status(ctx, now=NOW).machines[0].machine
    central = store(tmp_path)
    central.ingest(exact, NOW, final=True)
    original = (source / manifest.MANIFEST_NAME).read_bytes()
    retained = run_retention.retain((tmp_path / "central",), 1, apply=True)
    assert retained.deferred is None
    assert record.run_id not in retained.kept
    assert record.run_id not in retained.removed
    preserved = Path(central.preservation_location(exact)) / Path(model.RUN_ROOT).name / record.wid
    assert (preserved / manifest.MANIFEST_NAME).read_bytes() == original
    assert (preserved / "test-results" / record.results_dirs[0] / "report.json").exists()


def test_final_ack_validates_the_manifest_generation_actually_copied(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    source, _ = seed(disks, worker=worker, finalized=False)
    _, ctx = _world(tmp_path, monkeypatch, worker)
    exact = inventory.status(ctx, now=NOW).machines[0].machine
    read = archive._worker_inventory

    def change_at_snapshot(host, request):
        if request.get("whole") and request.get("snapshot"):
            path = source / manifest.MANIFEST_NAME
            record = json.loads(path.read_text())
            record["wid"] = "wrong-directory-identity"
            path.write_text(json.dumps(record))
        return read(host, request)

    monkeypatch.setattr(archive, "_worker_inventory", change_at_snapshot)
    with pytest.raises(ArchiveFailed, match="identity"):
        store(tmp_path).ingest(exact, NOW, final=True)
    assert not any(
        (path / archive.COMPLETE_FILE).exists() for path in (tmp_path / "central").glob("burst-1-101-preserved-*")
    )


def test_raw_final_copy_preserves_historical_completion_order(disks, tmp_path, monkeypatch):
    from cassini.fleet import run_retention

    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    source, older = seed(disks, worker=worker, run_id="older")
    old_stamp = int((NOW - timedelta(days=2)).timestamp() * 1_000_000_000)
    os.utime(source / manifest.MANIFEST_NAME, ns=(old_stamp, old_stamp))
    _, ctx = _world(tmp_path, monkeypatch, worker)
    exact = inventory.status(ctx, now=NOW).machines[0].machine
    central = store(tmp_path)
    newer_source, newer = seed(disks, run_id="newer")
    new_stamp = int((NOW - timedelta(days=1)).timestamp() * 1_000_000_000)
    os.utime(newer_source / manifest.MANIFEST_NAME, ns=(new_stamp, new_stamp))
    central.ingest(WORKER, NOW)
    central.ingest(exact, NOW, final=True)

    preserved = Path(central.preservation_location(exact)) / Path(model.RUN_ROOT).name / older.wid
    assert (preserved / manifest.MANIFEST_NAME).stat().st_mtime_ns == old_stamp
    retained = run_retention.retain((tmp_path / "central",), 1, apply=True)
    assert retained.deferred is None
    assert retained.kept == (newer.run_id,)
    assert older.run_id in retained.removed
    assert archive.find_run((tmp_path / "central",), newer.wid, newer.run_id) is not None


def test_old_raw_generation_survives_source_cleanup_and_failed_retry(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    source, record = seed(disks, worker=worker, finalized=False)
    _, ctx = _world(tmp_path, monkeypatch, worker)
    exact = inventory.status(ctx, now=NOW).machines[0].machine
    central = store(tmp_path)
    central.ingest(exact, NOW, final=True)
    previous = Path(central.preservation_location(exact))
    complete = (previous / archive.COMPLETE_FILE).read_bytes()
    relative = Path(Path(model.RUN_ROOT).name) / record.wid
    report = Path("test-results") / record.results_dirs[0] / "report.json"
    original = (previous / relative / report).read_bytes()
    (source / report).unlink()
    (source / record.log_path).write_bytes(b"new generation after source cleanup\n")

    with monkeypatch.context() as patch:
        patch.setattr(sync, "rsync_pull_tree", lambda *_args, **_kwargs: "new generation copy failed")
        with pytest.raises(ArchiveFailed):
            central.ingest(exact, NOW + timedelta(minutes=2), final=True)
    assert (previous / archive.COMPLETE_FILE).read_bytes() == complete
    assert (previous / relative / report).read_bytes() == original

    central.ingest(exact, NOW + timedelta(minutes=4), final=True)
    current = Path(central.preservation_location(exact))
    assert current != previous
    assert (current / relative / record.log_path).read_bytes() == b"new generation after source cleanup\n"
    assert (previous / relative / report).read_bytes() == original
    assert not (current / relative / report).exists()
    entries = central.entries()
    central.ingest(exact, NOW + timedelta(minutes=6), final=True)
    assert central.preservation_location(exact) == str(current)
    assert central.entries() == entries


def test_every_raw_generation_is_protected_while_its_exact_server_is_listed(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    source, record = seed(disks, worker=worker)
    _, ctx = _world(tmp_path, monkeypatch, worker)
    exact = inventory.status(ctx, now=NOW).machines[0].machine
    central = store(tmp_path)
    central.ingest(exact, NOW, final=True)
    (source / record.log_path).write_bytes(b"a later diagnostic generation\n")
    central.ingest(exact, NOW + timedelta(minutes=2), final=True)
    entries = central.entries()
    assert len(entries) == 2
    fleet = inventory.status(ctx, now=NOW + timedelta(days=365))
    retention = reconcile.archive_retention(fleet)
    assert not retention.errors
    assert len(retention.decisions) == 2
    assert all(item.listed and item.verdict.action.value == "keep" for item in retention.decisions)


@pytest.mark.parametrize("finalized", [False, True])
def test_final_preservation_keeps_manifest_declared_custom_logs(disks, tmp_path, monkeypatch, finalized):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    source, record = seed(disks, worker=worker, finalized=finalized)
    record = replace(record, log_path="custom-diagnostics.txt", image_events_path="custom-image-events.jsonl")
    manifest.write(str(source), record)
    (source / record.log_path).write_bytes(b"recoverable custom log")
    (source / record.image_events_path).write_bytes(b"recoverable image events")
    _, ctx = _world(tmp_path, monkeypatch, worker)
    exact = inventory.status(ctx, now=NOW).machines[0].machine
    central = store(tmp_path)
    central.ingest(exact, NOW, final=True)
    copied = Path(central.preservation_location(exact)) / Path(model.RUN_ROOT).name / record.wid
    assert (copied / record.log_path).read_bytes() == b"recoverable custom log"
    assert (copied / record.image_events_path).read_bytes() == b"recoverable image events"


def test_reuse_rechecks_archived_bytes_before_acknowledging_the_same_generation(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    _, record = seed(disks, worker=worker, finalized=False)
    _, ctx = _world(tmp_path, monkeypatch, worker)
    exact = inventory.status(ctx, now=NOW).machines[0].machine
    central = store(tmp_path)
    central.ingest(exact, NOW, final=True)
    saved = Path(central.preservation_location(exact))
    payload = saved / Path(model.RUN_ROOT).name / record.wid / "test-results" / record.results_dirs[0] / "report.json"
    payload.write_bytes(b'{"passed":2}')
    with pytest.raises(ArchiveFailed, match="does not match"):
        central.ingest(exact, NOW + timedelta(minutes=2), final=True)
    assert len(central.entries()) == 1


def test_failed_final_directory_sync_is_retried_before_reusing_a_complete_copy(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    seed(disks, worker=worker, finalized=False)
    _, ctx = _world(tmp_path, monkeypatch, worker)
    exact = inventory.status(ctx, now=NOW).machines[0].machine
    central = store(tmp_path)
    sync_directory = archive._sync_directory
    attempts = 0

    def late_failure(path):
        nonlocal attempts
        if "-preserved-" in path.name and (path / archive.COMPLETE_FILE).exists():
            attempts += 1
            if attempts == 1:
                raise OSError("late archive directory fsync failed")
        return sync_directory(path)

    monkeypatch.setattr(archive, "_sync_directory", late_failure)
    with pytest.raises(OSError, match="late archive"):
        central.ingest(exact, NOW, final=True)
    central.ingest(exact, NOW + timedelta(minutes=2), final=True)
    assert attempts >= 2, "an existing COMPLETE cannot bypass the failed durability boundary"


def test_preservation_syncs_the_archive_parent_before_acknowledgement(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    seed(disks, worker=worker, finalized=False)
    _, ctx = _world(tmp_path, monkeypatch, worker)
    exact = inventory.status(ctx, now=NOW).machines[0].machine
    central = store(tmp_path)
    sync_directory = archive._sync_directory
    seen = []

    def witness(path):
        seen.append(path)
        return sync_directory(path)

    monkeypatch.setattr(archive, "_sync_directory", witness)
    central.ingest(exact, NOW, final=True)
    assert tmp_path / "central" in seen


def test_reuse_refuses_a_completion_that_does_not_name_the_started_copy(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    seed(disks, worker=worker, finalized=False)
    _, ctx = _world(tmp_path, monkeypatch, worker)
    exact = inventory.status(ctx, now=NOW).machines[0].machine
    central = store(tmp_path)
    central.ingest(exact, NOW, final=True)
    complete = Path(central.preservation_location(exact)) / archive.COMPLETE_FILE
    payload = json.loads(complete.read_text())
    payload["copied_at"] = (NOW + timedelta(minutes=1)).isoformat()
    complete.write_text(json.dumps(payload))
    with pytest.raises(ArchiveFailed):
        central.ingest(exact, NOW + timedelta(minutes=2), final=True)


def test_completed_count_retention_protects_all_listed_server_generations(disks, tmp_path, monkeypatch):
    from cassini.fleet import run_retention

    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    source, record = seed(disks, worker=worker)
    _, ctx = _world(tmp_path, monkeypatch, worker)
    exact = inventory.status(ctx, now=NOW).machines[0].machine
    central = store(tmp_path)
    central.ingest(exact, NOW, final=True)
    first = Path(central.preservation_location(exact))
    (source / record.log_path).write_bytes(b"newer diagnostic generation\n")
    central.ingest(exact, NOW + timedelta(minutes=2), final=True)
    second = Path(central.preservation_location(exact))
    new_source, newest = seed(disks, run_id="newest")
    stamp = int((NOW + timedelta(days=365)).timestamp() * 1_000_000_000)
    os.utime(new_source / manifest.MANIFEST_NAME, ns=(stamp, stamp))
    central.ingest(WORKER, NOW)

    retained = run_retention.retain(
        (tmp_path / "central",), 1, apply=True, alive=frozenset({central.entry_name(exact)})
    )

    assert retained.deferred is None
    assert retained.kept == (newest.run_id,)
    assert record.run_id not in retained.removed
    relative = Path(Path(model.RUN_ROOT).name) / record.wid / record.log_path
    assert (first / relative).read_bytes() == b"finished\n"
    assert (second / relative).read_bytes() == b"newer diagnostic generation\n"


def test_relative_archive_configuration_returns_an_absolute_authoritative_location(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    _roots(disks, worker.ssh_alias)
    seed(disks, worker=worker, finalized=False)
    _, ctx = _world(tmp_path, monkeypatch, worker)
    exact = inventory.status(ctx, now=NOW).machines[0].machine
    monkeypatch.chdir(tmp_path)
    central = archive.RsyncArchiver(Path("relative-central"))
    central.ingest(exact, NOW, final=True)
    saved = Path(central.preservation_location(exact))
    assert saved.is_absolute()
    assert saved.parent == tmp_path / "relative-central"
    assert (saved / archive.COMPLETE_FILE).is_file()
