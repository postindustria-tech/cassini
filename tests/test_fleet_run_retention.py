"""Count actual completed run identities across servers, roots and projects."""

import json
import os
from dataclasses import asdict
from datetime import datetime, timezone

import pytest

from cassini import lifecycle, manifest
from cassini.fleet import archive, config, run_retention


def entry(root, name):
    dest = root / name
    dest.mkdir(parents=True)
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    identity = {"pool": "spot", "server": name, "id": name, "copied_at": stamp}
    (dest / archive.MARKER_FILE).write_text(json.dumps({**identity, "format": 2}))
    (dest / archive.COMPLETE_FILE).write_text(json.dumps(identity))
    return dest


def run(dest, number, *, wid="project-one", current=False, finalized=True, shared=None, displaced_by=None):
    run_id = f"{number:032x}"
    work = dest / "sa-runs" / wid
    work.mkdir(parents=True, exist_ok=True)
    directory = shared or f"reports-{number}"
    report = work / "test-results" / directory
    report.mkdir(parents=True, exist_ok=True)
    (report / "e2e.xml").write_text(f"<testsuite name='{number}'/>")
    log = f".cassini-supervisor-{run_id}.log"
    (work / log).write_text(f"run {number}")
    (work / lifecycle.slice_report_name(run_id)).write_text("slice")
    record = manifest.Manifest(
        run_id, wid, (), 0, results_dirs=(directory,), log_path=log, finalized=finalized, displaced_by=displaced_by
    )
    path = work / (manifest.MANIFEST_NAME if current else manifest.displaced_name(run_id))
    path.write_text(json.dumps(asdict(record)))
    os.utime(path, ns=(number * 1_000_000_000, number * 1_000_000_000))
    return path, report, record


def test_fifty_one_runs_on_one_server_keeps_latest_fifty_and_fetchable_reports(tmp_path):
    dest = entry(tmp_path, "spot-one")
    records = [run(dest, i, current=i == 51) for i in range(1, 52)]
    planned = run_retention.retain((tmp_path,), 50, apply=False)
    assert len(planned.kept) == 50 and planned.removed == (records[0][2].run_id,)
    assert records[0][1].exists(), "a dry run deleted results"
    done = run_retention.retain((tmp_path,), 50, apply=True)
    assert done == planned
    assert not records[0][0].exists() and not records[0][1].exists()
    assert all(path.exists() and report.exists() for path, report, _ in records[1:])
    latest = archive._run_in_entry(archive._entry(dest), "project-one", records[-1][2].run_id)
    assert latest is not None and latest.record.run_id == records[-1][2].run_id


def test_failed_payload_cleanup_keeps_manifest_for_the_next_retention_tick(tmp_path, monkeypatch):
    dest = entry(tmp_path, "one")
    old = run(dest, 1)
    latest = run(dest, 2, current=True)
    remove = archive.remove_artifact
    fail = True

    def fail_once(path):
        nonlocal fail
        if path == old[1] and fail:
            fail = False
            raise PermissionError("payload is temporarily inaccessible")
        remove(path)

    monkeypatch.setattr(archive, "remove_artifact", fail_once)
    with pytest.raises(PermissionError):
        run_retention.retain((tmp_path,), 1, apply=True)
    assert old[0].exists() and old[1].exists()
    retried = run_retention.retain((tmp_path,), 1, apply=True)
    assert retried.removed == (old[2].run_id,)
    assert not old[0].exists() and not old[1].exists()
    assert latest[0].exists() and latest[1].exists()


def test_failed_legacy_cleanup_keeps_manifest_until_worktree_payload_is_gone(tmp_path, monkeypatch):
    dest = entry(tmp_path, "one")
    old = run(dest, 1, wid="old-project")
    latest = run(dest, 2, wid="new-project", current=True)
    legacy = old[0].parent / "test-results/historical-without-ownership"
    legacy.mkdir()
    (legacy / "old.xml").write_text("legacy")
    rmtree = archive.shutil.rmtree
    fail = True

    def fail_cleanup(path, *args, **kwargs):
        if fail and path in {old[0].parent, legacy.parent}:
            raise PermissionError("legacy reports are temporarily inaccessible")
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(archive.shutil, "rmtree", fail_cleanup)
    with pytest.raises(PermissionError):
        run_retention.retain((tmp_path,), 1, apply=True)
    assert old[0].exists() and (legacy / "old.xml").exists()
    fail = False
    retried = run_retention.retain((tmp_path,), 1, apply=True)
    assert retried.removed == (old[2].run_id,)
    assert not old[0].parent.exists() and latest[1].exists()


def test_selection_is_global_and_duplicate_copies_count_once(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    first = entry(one, "spot-one")
    second = entry(two, "burst-two")
    oldest = run(first, 1)
    duplicate = run(first, 2)
    run(second, 2)
    newest = run(second, 3, wid="project-two")
    done = run_retention.retain((one, two), 2, apply=True)
    assert set(done.kept) == {duplicate[2].run_id, newest[2].run_id}
    assert not oldest[1].exists() and duplicate[1].exists() and newest[1].exists()


def test_copy_or_reader_lock_defers_entire_selection(tmp_path):
    one, two = entry(tmp_path, "one"), entry(tmp_path, "two")
    oldest = run(one, 1)
    run(two, 2)
    with archive._sole_copy(two):
        done = run_retention.retain((tmp_path,), 1, apply=True)
        assert done.deferred is not None
        assert oldest[1].exists()
    assert run_retention.retain((tmp_path,), 1, apply=True).removed == (oldest[2].run_id,)


def test_incomplete_copy_defers_and_provisional_run_protects_shared_workdir(tmp_path):
    dest = entry(tmp_path, "one")
    old = run(dest, 1)
    (dest / archive.COMPLETE_FILE).unlink()
    assert run_retention.retain((tmp_path,), 1, apply=True).deferred
    assert old[1].exists()
    marker = json.loads((dest / archive.MARKER_FILE).read_text())
    (dest / archive.COMPLETE_FILE).write_text(json.dumps(marker))
    pending = run(dest, 2, current=True, finalized=False)
    run(dest, 3, wid="another-project")
    done = run_retention.retain((tmp_path,), 1, apply=True)
    assert not done.removed
    assert old[1].exists() and pending[1].exists()


def test_shared_results_and_live_server_copies_are_protected(tmp_path):
    dest = entry(tmp_path, "one")
    old = run(dest, 1, shared="shared-results")
    latest = run(dest, 2, shared="shared-results", current=True)
    assert run_retention.retain((tmp_path,), 1, apply=True, alive=frozenset({"one"})).removed == ()
    done = run_retention.retain((tmp_path,), 1, apply=True)
    assert done.removed == (old[2].run_id,)
    assert old[1].exists() and latest[0].exists()


@pytest.mark.parametrize("value", ["../outside", "/outside", ".."])
def test_untrusted_manifest_paths_never_escape_archive(tmp_path, value):
    dest = entry(tmp_path, "one")
    old = run(dest, 1)
    run(dest, 2)
    data = json.loads(old[0].read_text())
    data["results_dirs"] = [value]
    old[0].write_text(json.dumps(data))
    assert run_retention.retain((tmp_path,), 1, apply=True).deferred
    assert old[1].exists()


def test_symlink_in_results_never_removes_external_files(tmp_path):
    root = tmp_path / "archives"
    dest = entry(root, "one")
    old = run(dest, 1)
    run(dest, 2)
    external = tmp_path / "external"
    old[1].rename(external)
    old[1].symlink_to(external, target_is_directory=True)
    assert run_retention.retain((root,), 1, apply=True).deferred
    assert (external / "e2e.xml").exists()


def test_explicit_displacement_orders_the_replacing_run_first(tmp_path):
    dest = entry(tmp_path, "one")
    new = run(dest, 2, current=True)
    old = run(dest, 1, displaced_by=new[2].run_id)
    os.utime(old[0], ns=(10_000_000_000, 10_000_000_000))
    done = run_retention.retain((tmp_path,), 1, apply=True)
    assert done.kept == (new[2].run_id,)
    assert not old[1].exists() and new[1].exists()


@pytest.mark.parametrize("value", ["true", "0", "-1", '"50"', "1.5"])
def test_bad_retention_configuration_is_refused(tmp_path, value):
    path = tmp_path / "fleet.toml"
    path.write_text(f"archive_keep_runs = {value}\n")
    with pytest.raises(config.FleetConfigError, match="positive whole number"):
        config.load(path)


def test_count_retention_configuration_loads(tmp_path):
    path = tmp_path / "fleet.toml"
    path.write_text("archive_keep_runs = 50\n")
    assert config.load(path).archive_keep_runs == 50


def test_legacy_archive_counts_completed_runs_without_requiring_new_copy_markers(tmp_path):
    dest = entry(tmp_path, "legacy")
    marker = json.loads((dest / archive.MARKER_FILE).read_text())
    marker.pop("format")
    (dest / archive.MARKER_FILE).write_text(json.dumps(marker))
    (dest / archive.COMPLETE_FILE).unlink()
    old = run(dest, 1)
    latest = run(dest, 2, current=True)
    done = run_retention.retain((tmp_path,), 1, apply=True)
    assert done.kept == (latest[2].run_id,)
    assert not old[1].exists() and latest[1].exists()


def test_reconcile_cli_applies_global_run_retention_only_with_apply(world, tmp_path):
    from tests.fleet_world import pool

    root = tmp_path / "archives"
    dest = entry(root, "one")
    old = run(dest, 1)
    latest = run(dest, 2, current=True)
    world.make("archive_keep_runs = 1\n" + pool().replace("/srv/fleet-archive", str(root)), {}, [])
    dry = world.cli("reconcile", "--json")
    assert dry.exit_code == 0, dry.output
    assert old[1].exists()
    expected = {"kept": [latest[2].run_id], "removed": [old[2].run_id], "deferred": None}
    assert json.loads(dry.stdout)["run_retention"] == expected
    done = world.cli("reconcile", "--apply", "--json")
    assert done.exit_code == 0, done.output
    payload = json.loads(done.stdout)["run_retention"]
    assert payload == expected
    assert not old[1].exists() and latest[1].exists()


def test_fully_expired_worktree_removes_shared_and_legacy_results(tmp_path):
    dest = entry(tmp_path, "one")
    old = run(dest, 1, wid="old-project")
    (old[0].parent / "coverage.json").write_text("{}")
    unknown_reports = old[0].parent / "test-results" / "historical-without-ownership"
    unknown_reports.mkdir()
    (unknown_reports / "old.xml").write_text("legacy")
    latest = run(dest, 2, wid="new-project", current=True)
    run_retention.retain((tmp_path,), 1, apply=True)
    assert not old[0].parent.exists()
    assert latest[1].exists()


def test_fully_expired_worktree_unlinks_unknown_symlink_without_touching_target(tmp_path):
    root = tmp_path / "archives"
    dest = entry(root, "one")
    old = run(dest, 1, wid="old-project")
    latest = run(dest, 2, wid="new-project", current=True)
    external = tmp_path / "external"
    external.mkdir()
    (external / "keep.txt").write_text("outside the archive")
    (old[0].parent / "historical-link").symlink_to(external, target_is_directory=True)
    run_retention.retain((root,), 1, apply=True)
    assert not old[0].parent.exists() and latest[1].exists()
    assert (external / "keep.txt").read_text() == "outside the archive"


def test_run_started_without_a_completed_manifest_protects_the_worktree(tmp_path):
    dest = entry(tmp_path, "one")
    old = run(dest, 1, wid="pending-project")
    started = {"run_id": f"{3:032x}", "wid": "pending-project", "started_at": "2026-01-01T00:00:00Z"}
    (old[0].parent / manifest.RUN_STARTED_NAME).write_text(json.dumps(started))
    run(dest, 2, wid="new-project")
    done = run_retention.retain((tmp_path,), 1, apply=True)
    assert not done.removed and old[1].exists()
