"""Fetch after controller-side deletion, with different launcher/controller roots.

The provider deletion and archive use the real reaper and real rsync. SSH is
replaced at the controller transport boundary by a separate local Python
process running the exact standalone reader that would be sent to root@host.
It gets a different fleet configuration, so local-root assumptions fail.
"""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cassini import main, manifest, results
from cassini.fleet import archive, archive_reader, archive_snapshot, controller, service
from cassini.fleet.ports import ArchiveFailed
from tests import capabilities, test_fleet_archive_fetch
from tests.test_fleet_archive_fetch import RUN, STAMP, WID, _deleted_archive

world = test_fleet_archive_fetch.world
boxes = test_fleet_archive_fetch.boxes


@pytest.fixture
def remote_archive(world, boxes, tmp_path, monkeypatch):
    local = _deleted_archive(world, boxes, tmp_path)
    remote = tmp_path / "controller-only-archive"
    local.rename(remote)
    config = tmp_path / "controller-fleet.toml"
    config.write_text(f'[pool]\narchive_root = "{remote}"\n')
    monkeypatch.setenv("CASSINI_FLEET_CONTROLLER", "root@controller.invalid")
    reached = []

    def run(host, request, *, timeout_s=60.0):
        input_text = json.dumps(request)
        script = Path(controller.__file__).with_name("archive_reader.py").read_text()
        argv = ["python3", "-c", script]
        assert host == "root@controller.invalid"
        assert argv[:2] == ["python3", "-c"]
        assert timeout_s <= 300
        reached.append(json.loads(input_text))
        return subprocess.run(
            [sys.executable, *argv[1:]],
            input=input_text,
            text=True,
            capture_output=True,
            check=False,
            env={**os.environ, "CASSINI_FLEET_CONFIG": str(config)},
            timeout=10,
        )

    monkeypatch.setattr(controller, "read_archive", run)
    return remote, config, reached


def test_controller_uses_its_own_archive_roots_and_returns_only_this_runs_files(remote_archive, tmp_path):
    remote, _, reached = remote_archive
    run = remote / "burst-1-101" / "sa-runs" / WID
    sibling = run / "test-results" / "another-runs-results"
    sibling.mkdir()
    (sibling / "foreign.json").write_text("{}")
    client = tmp_path / "client"
    with service.archived_run(WID, RUN, controller_fallback=True) as found:
        assert found is not None
        temporary = found.path
        assert str(remote) in found.source
        assert not (found.path / "test-results" / sibling.name).exists()
        assert (found.path / "test-results" / STAMP / "e2e.json").exists()
        results.pull_reports(str(found.path), str(client), local_source=True)
        attributed = results.attribute(str(client), RUN)
        assert attributed.results.totals["e2e"]["passed"] == 3
    assert not temporary.exists()
    assert len(reached) == 1


def test_controller_reader_does_not_create_locks_in_unrelated_directories(remote_archive):
    remote, _, _ = remote_archive
    unrelated = remote / "personal-files"
    unrelated.mkdir()
    (unrelated / "keep.txt").write_text("leave this directory alone")
    with service.archived_run(WID, RUN, controller_fallback=True) as found:
        assert found is not None
    assert {path.name for path in unrelated.iterdir()} == {"keep.txt"}
    assert not (remote / f"{archive.LOCK_FILE}-{unrelated.name}").exists()


def test_reclaimed_server_fetch_recovers_controller_copy_without_polling_the_server(
    remote_archive,
    tmp_path,
    monkeypatch,
):
    _, _, reached = remote_archive
    client = tmp_path / "client"
    client.mkdir()
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(client))
    per_run = main.PerRun(f"{WID}:{RUN}", WID, main.RunHost("fleet-burst-1", RUN, None, ()), capabilities.observer())
    monkeypatch.setattr(main, "_per_run", lambda _: per_run)
    report = main.ReconcileReport(WID, RUN, main.ReconcileState.RECLAIMED, None, None, "provider reclaimed it", None)
    monkeypatch.setattr(main, "_reclaimed", lambda *a, **k: report)

    def forbidden(*args, **kwargs):
        pytest.fail("a deleted server cannot be polled or read")

    monkeypatch.setattr(main.PerRun, "target", forbidden)
    monkeypatch.setattr(main, "remote_manifest_unchecked", forbidden)
    answer = CliRunner().invoke(main.app, ["fetch", "--json", RUN])
    assert answer.exit_code == 0, (answer.output, answer.exception)
    payload = json.loads(answer.stdout)
    assert (payload["run_id"], payload["state"], payload["outcome"]) == (RUN, "finished", "passed")
    assert (client / "test-results" / STAMP / "e2e.json").exists()
    assert len(reached) == 1


def test_running_status_does_not_contact_the_controller_archive(remote_archive, monkeypatch):
    _, _, reached = remote_archive
    per_run = main.PerRun(f"{WID}:{RUN}", WID, main.RunHost("live-server", RUN, None, ()), capabilities.observer())
    monkeypatch.setattr(main, "_per_run", lambda _: per_run)
    monkeypatch.setattr(main, "_reclaimed", lambda *a, **k: None)
    monkeypatch.setattr(main.PerRun, "target", lambda _: main.Target(None, "/srv/sa-runs/" + WID, None, RUN))
    monkeypatch.setattr(main, "_note_other_runs", lambda *a: None)
    report = main.ReconcileReport(WID, RUN, main.ReconcileState.RUNNING, None, None, None, None)
    monkeypatch.setattr(main, "reconcile", lambda *a, **k: report)
    answer = CliRunner().invoke(main.app, ["status", "--json", RUN])
    assert answer.exit_code == 0, (answer.output, answer.exception)
    assert json.loads(answer.stdout)["state"] == "running"
    assert reached == []


@pytest.mark.parametrize("change", ["provisional", "wrong-id", "old-generation"])
def test_controller_never_returns_an_unproven_copy(remote_archive, change):
    remote, _, _ = remote_archive
    entry = remote / "burst-1-101"
    path = entry / "sa-runs" / WID / manifest.MANIFEST_NAME
    record = json.loads(path.read_text())
    if change == "provisional":
        record["finalized"] = False
        path.write_text(json.dumps(record))
    elif change == "wrong-id":
        record["run_id"] = "other"
        path.write_text(json.dumps(record))
    else:
        (entry / archive.COMPLETE_FILE).write_text(json.dumps({"copied_at": "2000-01-01"}))
    with service.archived_run(WID, RUN, controller_fallback=True) as found:
        assert found is None


def test_controller_legacy_retention_cannot_return_a_torn_snapshot(remote_archive, monkeypatch):
    _, config, reached = remote_archive
    with service.archived_run(WID, RUN, controller_fallback=True) as found:
        assert found is not None
    request = reached[0]
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(config))
    add = archive_reader._add

    def changing(tar, source, name, seen):
        add(tar, source, name, seen)
        if name.endswith("e2e.json"):
            source.unlink()

    monkeypatch.setattr(archive_reader, "_add", changing)
    with pytest.raises(OSError, match="changed"):
        archive_reader.read(request)


def test_controller_snapshot_holds_the_stable_entry_lock_through_copy(remote_archive, monkeypatch):
    remote, config, reached = remote_archive
    with service.archived_run(WID, RUN, controller_fallback=True) as found:
        assert found is not None
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(config))
    add = archive_reader._add
    checked = []

    def checking(tar, source, name, seen):
        with pytest.raises(ArchiveFailed):
            with archive._sole_copy(remote / "burst-1-101"):
                pytest.fail("a concurrent archive writer entered during the controller snapshot")
        checked.append(name)
        add(tar, source, name, seen)

    monkeypatch.setattr(archive_reader, "_add", checking)
    assert archive_reader.read(reached[0])["found"] is True
    assert checked


def test_controller_failure_is_a_reported_fallback_not_a_status_traceback(remote_archive, monkeypatch, capsys):
    def unavailable(*args, **kwargs):
        raise controller.ControllerError("SSH deadline exceeded")

    monkeypatch.setattr(controller, "read_archive", unavailable)
    with service.archived_run(WID, RUN, controller_fallback=True) as found:
        assert found is None
    assert "SSH deadline exceeded" in capsys.readouterr().err


def test_invalid_controller_override_is_a_reported_fallback(remote_archive, monkeypatch, capsys):
    _, _, reached = remote_archive
    monkeypatch.setenv(controller.HOST_ENV, "-oProxyCommand=invalid")
    per_run = main.PerRun(f"{WID}:{RUN}", WID, main.RunHost("gone-server", RUN, None, ()), capabilities.observer())
    with main._archived_run(per_run, controller_fallback=True) as found:
        assert found is None
    assert "controller_host" in capsys.readouterr().err
    assert reached == []


@pytest.mark.parametrize("kind", ["traversal", "symlink", "hardlink"])
def test_controller_payload_cannot_escape_its_temporary_directory(tmp_path, kind):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as tar:
        member = tarfile.TarInfo("../escape" if kind == "traversal" else "link")
        if kind != "traversal":
            member.type = tarfile.SYMTYPE if kind == "symlink" else tarfile.LNKTYPE
            member.linkname = "/etc/passwd"
        tar.addfile(member)
    with pytest.raises(ArchiveFailed, match="unsafe"):
        archive_snapshot.unpack(base64.b64encode(output.getvalue()).decode(), tmp_path / "snapshot")
    assert not (tmp_path / "escape").exists()
