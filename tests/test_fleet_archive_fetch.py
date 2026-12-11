"""An idle deletion preserves reports that fetch can read after the host is gone."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cassini import main, manifest, results
from cassini.fleet import archive
from cassini.fleet.ports import ArchiveFailed
from tests import capabilities, fleet_world, test_fleet_archive_results
from tests.test_fleet_archive_results import _idle_server
from tests.test_fleet_archive_skips_pulled_runs import _full_run

WID = "sa-12345678"
RUN = "a" * 32
OTHER = "b" * 32
STAMP = "innet_221126_1000"
world = fleet_world.world
boxes = test_fleet_archive_results.boxes


def _deleted_archive(world, boxes: Path, tmp_path: Path) -> Path:
    root = tmp_path / "archive"
    srv = boxes / "fleet-burst-1" / "srv"
    _full_run(srv / "sa-runs" / WID, RUN, STAMP)
    (srv / "sa-tests").mkdir()
    _idle_server(world, root)
    applied = world.cli("reconcile", "--apply", "--json")
    assert applied.exit_code == 0, applied.output
    assert world.deleted() == ["101"], applied.output
    return root


@pytest.mark.parametrize("command", ["status", "fetch"])
def test_deleted_server_fetch_uses_its_completed_archive(world, boxes, tmp_path, monkeypatch, command):
    root = _deleted_archive(world, boxes, tmp_path)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(worktree))
    observer = capabilities.observer()
    per_run = main.PerRun(f"{WID}:{RUN}", WID, main.RunHost("fleet-burst-1", RUN, None, ()), observer)
    monkeypatch.setattr(main, "_per_run", lambda _: per_run)

    def forbidden(*args, **kwargs):
        pytest.fail("a deleted server's archived run must never read its daemon or disk")

    monkeypatch.setattr(main, "_reclaimed", forbidden)
    monkeypatch.setattr(main.state, "is_live", forbidden)
    monkeypatch.setattr(main, "remote_manifest_unchecked", forbidden)
    monkeypatch.setattr(main, "remote_manifest_verified", forbidden)
    monkeypatch.setattr(main.results, "mark_pulled", forbidden)
    monkeypatch.setattr(main.runtime, "verified_daemon", forbidden)
    answer = CliRunner().invoke(main.app, [command, "--json", f"{WID}:{RUN}"])
    assert answer.exit_code == 0, (answer.output, answer.exception)
    report = json.loads(answer.stdout)
    assert (report["run_id"], report["state"], report["outcome"]) == (RUN, "finished", "passed")
    assert str(root) in answer.stderr
    assert (worktree / "test-results" / STAMP / "e2e.json").exists()
    own = results.attribute(str(worktree), RUN)
    assert isinstance(own.results, results.AttributedResults)
    assert own.results.totals["e2e"]["passed"] == 3


@pytest.mark.parametrize("completion", [{}, {"copied_at": "2000-01-01T00:00:00+00:00"}])
def test_archive_lookup_refuses_a_partial_copy_and_another_runs_record(world, boxes, tmp_path, completion):
    root = _deleted_archive(world, boxes, tmp_path)
    entry = root / "burst-1-101"
    assert archive.find_run((root,), WID, RUN) is not None
    assert archive.find_run((root,), WID, OTHER) is None
    (entry / archive.COMPLETE_FILE).write_text(json.dumps(completion))
    assert archive.find_run((root,), WID, RUN) is None


def test_archive_fetch_holds_the_copy_against_retention_and_another_writer(world, boxes, tmp_path):
    root = _deleted_archive(world, boxes, tmp_path)
    store = archive.RsyncArchiver(root)
    entry = store.entries()[0]
    with archive.open_run((root,), WID, RUN) as found:
        assert found is not None
        assert store.remove(entry) is False
        assert archive.find_run((root,), WID, RUN) is None
        assert manifest.read_own(str(found.path), RUN) is not None
    assert store.remove(entry) is True


def test_retention_lock_survives_removing_and_recreating_the_entry(world, boxes, tmp_path, monkeypatch):
    root = _deleted_archive(world, boxes, tmp_path)
    store = archive.RsyncArchiver(root)
    entry = store.entries()[0]
    remove_tree = shutil.rmtree
    attempted = []

    def competing_writer(path):
        remove_tree(path)
        # A writer makes its directory before locking. Its lock must still
        # conflict with retention's after that directory was removed.
        path.mkdir()
        with pytest.raises(ArchiveFailed):
            with archive._sole_copy(path):
                pytest.fail("a second lock inode admitted a writer during retention")
        attempted.append(path)

    monkeypatch.setattr(archive.shutil, "rmtree", competing_writer)
    assert store.remove(entry) is True
    assert attempted == [Path(entry.path)]


def test_archive_removed_after_listing_does_not_break_fetch(world, boxes, tmp_path, monkeypatch):
    root = _deleted_archive(world, boxes, tmp_path)
    entries = archive.RsyncArchiver(root).entries()
    assert len(entries) == 1
    assert archive.RsyncArchiver(root).remove(entries[0]) is True
    monkeypatch.setattr(archive.RsyncArchiver, "entries", lambda self: entries)
    with archive.open_run((root,), WID, RUN) as found:
        assert found is None


def test_legacy_copy_lock_blocks_new_readers_and_retention(world, boxes, tmp_path):
    root = _deleted_archive(world, boxes, tmp_path)
    store = archive.RsyncArchiver(root)
    [entry] = store.entries()
    with (Path(entry.path) / archive.LOCK_FILE).open("a") as legacy:
        fcntl.flock(legacy, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert archive.find_run((root,), WID, RUN) is None
        assert store.remove(entry) is False
        assert Path(entry.path).is_dir()
    assert archive.find_run((root,), WID, RUN) is not None


def test_retention_establishes_a_missing_legacy_lock_without_restarting_its_clock(tmp_path):
    entry = tmp_path / "archive" / "legacy-entry"
    entry.mkdir(parents=True)
    old = 1_600_000_000_000_000_000
    os.utime(entry, ns=(old, old))
    with archive._sole_copy(entry, preserve_legacy_clock=True):
        assert entry.stat().st_mtime_ns == old
        with (entry / archive.LOCK_FILE).open("a") as legacy_writer:
            with pytest.raises(BlockingIOError):
                fcntl.flock(legacy_writer, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_a_completed_archive_cannot_finish_a_run_still_waiting_for_final_grading(world, boxes, tmp_path):
    root = _deleted_archive(world, boxes, tmp_path)
    run_dir = root / "burst-1-101" / "sa-runs" / WID
    own = manifest.read_own(str(run_dir), RUN)
    assert own is not None
    manifest.write(str(run_dir), replace(own, finalized=False))
    # A copy can complete even if deletion then fails. This snapshot cannot
    # override a still-live supervisor's later final grading on that server.
    assert archive.find_run((root,), WID, RUN) is None


def test_an_unreadable_archive_does_not_prevent_remote_lookup(world, monkeypatch, tmp_path):
    world.make(fleet_world.pool(archive=tmp_path / "archive"), {}, [])
    per_run = main.PerRun(f"{WID}:{RUN}", WID, main.RunHost("live-server", RUN, None, ()), capabilities.observer())
    monkeypatch.setattr(main, "_per_run", lambda _: per_run)
    monkeypatch.setattr(main, "_reclaimed", lambda *args, **kwargs: None)
    monkeypatch.setattr(main.PerRun, "target", lambda _: main.Target(None, "/srv/sa-runs/" + WID, None, RUN))
    monkeypatch.setattr(main, "_note_other_runs", lambda *args: None)
    reached = []

    def remote(observer, wid, dest, **kwargs):
        reached.append(dest)
        return main.ReconcileReport(wid, RUN, main.ReconcileState.RUNNING, None, None, None, None)

    monkeypatch.setattr(main, "reconcile", remote)

    def unreadable(self):
        raise PermissionError("archive root is not readable")

    monkeypatch.setattr(archive.RsyncArchiver, "entries", unreadable)
    answer = CliRunner().invoke(main.app, ["status", "--json", f"{WID}:{RUN}"])
    assert answer.exit_code == 0, (answer.output, answer.exception)
    assert json.loads(answer.stdout)["state"] == "running"
    assert reached == ["/srv/sa-runs/" + WID]


def test_archive_lookup_reads_a_displaced_run_and_pulls_its_own_manifest(world, boxes, tmp_path):
    root = _deleted_archive(world, boxes, tmp_path)
    run_dir = root / "burst-1-101" / "sa-runs" / WID
    manifest.write(str(run_dir), manifest.Manifest(run_id=OTHER, wid=WID, suites=(), exit_code=1))
    found = archive.find_run((root,), WID, RUN)
    assert found is not None
    assert found.manifest_name == manifest.displaced_name(RUN)
    local = tmp_path / "client"
    pulled = results.pull_reports(
        str(found.path),
        str(local),
        local_source=True,
        manifest_name=found.manifest_name,
    )
    assert pulled.manifest
    assert results.attribute(str(local), RUN).manifest.run_id == RUN
    assert archive.find_run((root,), "../" + WID, RUN) is None
