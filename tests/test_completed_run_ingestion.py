"""Controller ingestion with real inventory subprocesses, rsync and filesystems.

Only SSH addressing is replaced: worker disks are local directories. No
launching client or Docker daemon participates in completed-run ingestion.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from cassini import fsutil, labels, lifecycle, manifest, model, runtime, supervisor, sync
from cassini.fleet import archive, config, context, controller, inventory, reconcile, run_retention, service, wire
from cassini.fleet.domain import Kind, Machine
from cassini.fleet.ports import ArchiveFailed
from tests.fleet_world import IDLE, World, paid_hour_ending, pool, server
from tests.test_fleet_archive_results import _on_this_machine

NOW = datetime(2026, 12, 2, tzinfo=timezone.utc)
WORKER = Machine(name="permanent", kind=Kind.PERMANENT, ssh_alias="permanent", max_runs=1)


@pytest.fixture
def disks(tmp_path, monkeypatch):
    boxes = tmp_path / "boxes"
    _route_disks(boxes, monkeypatch)
    return boxes


def _route_disks(boxes, monkeypatch):
    real_run = subprocess.run

    def run(argv, *args, **kwargs):
        if isinstance(argv, list) and argv and argv[0] == "rsync":
            snapshot_args = {
                arg: arg.split(":", 1)[1]
                for arg in argv
                if isinstance(arg, str) and ":/" in arg and "/cassini-results-" in arg
            }
            argv = _on_this_machine([snapshot_args.get(arg, arg) for arg in argv], boxes)
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)

    def remote(host, request, *, timeout_s=60, inventory=False):
        request = dict(request)
        if inventory and "roots" in request:
            request["roots"] = [str(boxes / host / root.lstrip("/")) for root in request["roots"]]

        def reader_process(argv, *args, **kwargs):
            assert argv[:2] == ["bash", "-c"]
            command = shlex.split(argv[2])
            prefix = ["sudo", "-n", "python3", "-c"] if inventory else ["python3", "-c"]
            assert command[: len(prefix)] == prefix
            # Only translate this fixed local test's privilege/interpreter
            # hop; execute the actual bundled source and runtime JSON input.
            kwargs["env"] = dict(os.environ)
            return real_run([sys.executable, "-c", command[-1]], *args, **kwargs)

        operation = runtime.read_completed_inventory if inventory else runtime.read_controller_archive
        with monkeypatch.context() as transport:
            transport.setattr(runtime, "on_host", lambda alias: True)
            transport.setattr(runtime.subprocess, "run", reader_process)
            done = operation(host, request, timeout=timeout_s)
        if inventory and done.returncode == 0:
            rows = json.loads(done.stdout)
            for row in rows:
                row["root"] = "/" + str(Path(row["root"]).relative_to(boxes / host))
            done = subprocess.CompletedProcess(done.args, done.returncode, json.dumps(rows), done.stderr)
        return done

    monkeypatch.setattr(controller, "read_completed_inventory", lambda *a, **k: remote(*a, inventory=True, **k))
    monkeypatch.setattr(controller, "read_archive", remote)


def seed(
    disks: Path,
    *,
    worker=WORKER,
    run_id="run-one",
    root=model.RUN_ROOT,
    kind=labels.Kind.RUN.value,
    finalized=True,
    wid="project",
) -> tuple[Path, manifest.Manifest]:
    workdir = disks / worker.ssh_alias / root.lstrip("/") / wid
    workdir.mkdir(parents=True, exist_ok=True)
    record = manifest.Manifest(
        run_id,
        wid,
        ("unit",),
        0,
        results_dirs=(run_id + "-reports",),
        finalized=finalized,
        log_path=supervisor.supervisor_log_name(run_id),
        kind=kind,
        executed=1,
    )
    reports = workdir / "test-results" / record.results_dirs[0]
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "report.json").write_text('{"passed":1}')
    (workdir / record.log_path).write_text("finished\n")
    if kind == labels.Kind.TEST.value:
        (workdir / lifecycle.slice_report_name(run_id)).write_text('<testsuite tests="1"/>')
    manifest.write(str(workdir), record)
    (workdir / "source.py").write_text("source must stay on worker")
    return workdir, record


def store(tmp_path) -> archive.RsyncArchiver:
    return archive.RsyncArchiver(tmp_path / "central")


@pytest.mark.parametrize(
    "kind,root", [(labels.Kind.RUN.value, model.RUN_ROOT), (labels.Kind.TEST.value, model.SLICE_ROOT)]
)
def test_permanent_completed_runs_are_ingested_without_a_client(disks, tmp_path, kind, root):
    _, record = seed(disks, root=root, kind=kind)
    central = store(tmp_path)
    assert central.ingest(WORKER, NOW) == (record.run_id,)
    with archive.open_run((tmp_path / "central",), record.wid, record.run_id) as found:
        assert found is not None and found.record == record
        assert (found.path / record.log_path).read_text() == "finished\n"
        assert (found.path / "test-results" / record.results_dirs[0] / "report.json").read_text() == '{"passed":1}'
        assert not (found.path / "source.py").exists()
        if kind == labels.Kind.TEST.value:
            assert (found.path / lifecycle.slice_report_name(record.run_id)).exists()


def test_prior_client_fetch_never_omits_central_reports(disks, tmp_path):
    from cassini import results

    workdir, record = seed(disks)
    # A genuine, proven pull marker would make the old deletion copy omit it.
    marker = workdir.parent / results.pull_marker_name(record.run_id)
    marker.write_text(results.PullMarker(record.run_id, record.wid, record.results_dirs, None).to_json())
    assert results.read_pull_marker(marker) is not None
    assert archive.pulled_skips(workdir.parent) == (f"/{record.wid}/test-results/{record.results_dirs[0]}/",)
    central = store(tmp_path)
    central.ingest(WORKER, NOW)
    found = archive.find_run((tmp_path / "central",), record.wid, record.run_id)
    assert found and (found.path / "test-results" / record.results_dirs[0] / "report.json").exists()


def test_displaced_exact_identity_and_duplicate_ingestion(disks, tmp_path, monkeypatch):
    _, older = seed(disks, run_id="old")
    _, newer = seed(disks, run_id="new")
    central = store(tmp_path)
    assert set(central.ingest(WORKER, NOW)) == {older.run_id, newer.run_id}
    assert len(central.entries()) == 2

    def no_copy(*args, **kwargs):
        pytest.fail("duplicate ingestion transferred payload again")

    monkeypatch.setattr(sync, "rsync_pull_tree", no_copy)
    assert central.ingest(WORKER, NOW) == ()
    for record in (older, newer):
        found = archive.find_run((tmp_path / "central",), record.wid, record.run_id)
        assert found and found.record.run_id == record.run_id
        assert (found.path / "test-results" / record.results_dirs[0] / "report.json").exists()


def test_provisional_is_not_published_and_fenced_final_copy_refuses_it(disks, tmp_path):
    seed(disks, finalized=False)
    central = store(tmp_path)
    assert central.ingest(WORKER, NOW) == ()
    assert central.entries() == ()
    with pytest.raises(ArchiveFailed, match="still provisional"):
        central.ingest(WORKER, NOW, final=True)


def test_interrupted_transfer_stays_hidden_and_retries(disks, tmp_path, monkeypatch):
    _, record = seed(disks)
    central = store(tmp_path)
    real_copy = sync.rsync_pull_tree

    def interrupted(*args, **kwargs):
        assert real_copy(*args, **kwargs) is None
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(sync, "rsync_pull_tree", interrupted)
        with pytest.raises(KeyboardInterrupt):
            central.ingest(WORKER, NOW)
    assert central.entries() == ()
    assert not list((tmp_path / "central" / ".ingested").iterdir())
    assert archive.find_run((tmp_path / "central",), record.wid, record.run_id) is None
    assert central.ingest(WORKER, NOW) == (record.run_id,)


def _ingest_until_sigkill(task_root: str):
    """Independent interpreter: do not fork pytest's profiling/xdist threads."""
    patch = pytest.MonkeyPatch()
    _route_disks(Path(task_root) / "boxes", patch)
    write = fsutil.write_atomically

    def kill_before_receipt(path, *args, **kwargs):
        if Path(path).parent.name == ".ingested":
            os.kill(os.getpid(), signal.SIGKILL)
        write(path, *args, **kwargs)

    patch.setattr(fsutil, "write_atomically", kill_before_receipt)
    store(Path(task_root)).ingest(WORKER, NOW)


def test_sigkill_after_publication_recovers_receipt_without_transfer(disks, tmp_path, monkeypatch):
    _, record = seed(disks)
    central = store(tmp_path)
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from tests.test_completed_run_ingestion import _ingest_until_sigkill; "
            "_ingest_until_sigkill(sys.argv[1])",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert child.returncode == -signal.SIGKILL, child.stderr
    assert len(central.entries()) == 1
    monkeypatch.setattr(sync, "rsync_pull_tree", lambda *a, **k: pytest.fail("recopied published payload"))
    assert central.ingest(WORKER, NOW) == (record.run_id,)
    assert central.ingest(WORKER, NOW) == ()


def test_payload_retention_does_not_forget_receipts_or_resurrect_runs(disks, tmp_path, monkeypatch):
    seed(disks)
    central = store(tmp_path)
    central.ingest(WORKER, NOW)
    receipt = next((tmp_path / "central" / ".ingested").iterdir())
    evidence = receipt.read_bytes()
    assert central.remove(central.entries()[0])
    monkeypatch.setattr(sync, "rsync_pull_tree", lambda *a, **k: pytest.fail("resurrected expired run"))
    assert central.ingest(WORKER, NOW) == ()
    assert receipt.read_bytes() == evidence


@pytest.mark.parametrize("problem", ["missing", "symlink", "changed"])
def test_incomplete_or_conflicting_payload_is_never_published(disks, tmp_path, problem):
    workdir, record = seed(disks)
    if problem == "missing":
        (workdir / record.log_path).unlink()
    elif problem == "symlink":
        (workdir / record.log_path).unlink()
        (workdir / record.log_path).symlink_to(workdir / "source.py")
    else:
        store(tmp_path).ingest(WORKER, NOW)
        manifest.write(str(workdir), replace(record, exit_code=1))
    with pytest.raises(ArchiveFailed):
        store(tmp_path).ingest(WORKER, NOW)
    assert len(store(tmp_path).entries()) == (1 if problem == "changed" else 0)


def test_controller_readback_recovers_reports_and_prefers_full_entry(disks, tmp_path, monkeypatch):
    _, record = seed(disks)
    central = store(tmp_path)
    central.ingest(WORKER, NOW)
    # Historical deletion copies may contain the manifest while omitting its
    # fetched payload. Both local and remote readers must prefer central data.
    legacy = tmp_path / "central" / "aaa-legacy"
    legacy_run = legacy / Path(model.RUN_ROOT).name / record.wid
    legacy_run.mkdir(parents=True)
    manifest.write(str(legacy_run), record)
    generation = {"format": archive.ENTRY_FORMAT, "pool": "burst", "copied_at": NOW.isoformat()}
    (legacy / archive.MARKER_FILE).write_text(json.dumps(generation))
    (legacy / archive.COMPLETE_FILE).write_text(json.dumps(generation))
    cfg = tmp_path / "fleet.toml"
    cfg.write_text(f'results_archive_root = "{tmp_path / "central"}"\n')
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))
    with service.archived_run(record.wid, record.run_id) as found:
        assert found and found.record == record
        assert found.path.parent.parent.name.startswith("run-")
    with archive.open_controller_run("controller", record.wid, record.run_id) as found:
        assert found and found.record == record
        assert (found.path / "test-results" / record.results_dirs[0] / "report.json").exists()


def test_staging_with_a_complete_marker_is_never_visible(disks, tmp_path, monkeypatch):
    _, record = seed(disks)
    central = store(tmp_path)
    rename = os.replace

    def interrupt_publish(source, destination):
        if Path(source).is_dir() and Path(source).name.startswith(".ingest-"):
            assert (Path(source) / archive.COMPLETE_FILE).exists()
            raise KeyboardInterrupt
        return rename(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt_publish)
        with pytest.raises(KeyboardInterrupt):
            central.ingest(WORKER, NOW)
    assert central.entries() == ()
    assert archive.find_run((tmp_path / "central",), record.wid, record.run_id) is None
    assert central.ingest(WORKER, NOW) == (record.run_id,)


def test_readback_holds_payload_against_duplicate_ingestion_and_retention(disks, tmp_path):
    _, record = seed(disks)
    central = store(tmp_path)
    central.ingest(WORKER, NOW)
    with archive.open_run((tmp_path / "central",), record.wid, record.run_id) as found:
        assert found
        assert central.remove(central.entries()[0]) is False
        with pytest.raises(ArchiveFailed, match="another copy"):
            central.ingest(WORKER, NOW)
    assert central.ingest(WORKER, NOW) == ()


def test_apply_ingests_permanent_and_ephemeral_and_reports_failures(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    world.make(
        '[[machine]]\nname = "permanent"\nmax_runs = 1\n' + pool(),
        servers=[server("101", "burst-1", created=NOW)],
        machines={"permanent": IDLE, "fleet-burst-1": IDLE},
    )
    ctx = context.build()
    ctx = replace(ctx, config=replace(ctx.config, results_archive_root=str(tmp_path / "central")))
    dry = reconcile.reconcile(context=ctx, now=NOW)
    assert not dry.ingested and "ingested" not in world.read()
    done = reconcile.reconcile(context=ctx, now=NOW, apply=True)
    assert set(done.ingested) == {"permanent", "burst-1"}
    assert set(world.read()["ingested"]) == {"permanent", "burst-1"}
    world_data = world.read()
    world_data["archive"] = {"ingest_fail": {"permanent": "disk full"}}
    world.path.write_text(json.dumps(world_data))
    failed = reconcile.reconcile(context=ctx, now=NOW, apply=True)
    assert failed.failed and "disk full" in failed.ingestion_errors["permanent"]
    assert wire.reconciled(failed)["ingestion_errors"] == dict(failed.ingestion_errors)


def test_permanent_only_fleet_ingests_without_any_pool(disks, tmp_path, monkeypatch):
    _, record = seed(disks)
    world = World(tmp_path, monkeypatch)
    world.make(
        f'results_archive_root = "{tmp_path / "central"}"\n[[machine]]\nname = "permanent"\nmax_runs = 1\n',
        machines={"permanent": IDLE},
    )
    ctx = replace(context.build(), archiver=lambda path: archive.RsyncArchiver(Path(path)))
    done = reconcile.reconcile(context=ctx, now=NOW, apply=True)
    assert not done.failed and done.ingested == {"permanent": (record.run_id,)}


def test_ephemeral_deletion_ingests_full_reports_before_reclaim(disks, tmp_path, monkeypatch):
    from cassini import results

    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    workdir, record = seed(disks, worker=worker)
    marker = workdir.parent / results.pull_marker_name(record.run_id)
    marker.write_text(results.PullMarker(record.run_id, record.wid, record.results_dirs, None).to_json())
    assert results.read_pull_marker(marker) is not None
    # Both roots exist on a real initialized worker, even with no slice yet.
    (disks / worker.ssh_alias / model.SLICE_ROOT.lstrip("/")).mkdir(parents=True)
    world = World(tmp_path, monkeypatch)
    world.make(
        f'results_archive_root = "{tmp_path / "central"}"\n' + world.pool(),
        machines={worker.ssh_alias: IDLE},
        servers=[
            server(
                "101",
                "burst-1",
                created=paid_hour_ending(NOW),
                busy_at=NOW - timedelta(hours=3),
                seen_at=NOW - timedelta(minutes=2),
            )
        ],
    )
    ctx = replace(context.build(), archiver=lambda path: archive.RsyncArchiver(Path(path)))
    done = reconcile.reconcile(context=ctx, now=NOW, apply=True)
    assert not done.failed and world.deleted() == ["101"]
    found = archive.find_run((tmp_path / "central",), record.wid, record.run_id)
    assert found and (found.path / "test-results" / record.results_dirs[0] / "report.json").exists()
    legacy = Path(ctx.config.pools[0].archive_root) / "burst-1-101" / Path(model.RUN_ROOT).name / record.wid
    assert not (legacy / "test-results" / record.results_dirs[0]).exists()


def test_controller_configuration_accepts_and_validates_root(tmp_path):
    path = tmp_path / "fleet.toml"
    path.write_text('results_archive_root = "/srv/results"\n')
    assert config.load(path).results_archive_root == "/srv/results"
    path.write_text('results_archive_root = ""\n')
    with pytest.raises(config.FleetConfigError, match="results_archive_root"):
        config.load(path)


@pytest.mark.parametrize("reply", ["ok", "offline", "wrong-server"])
def test_checkout_kill_requires_exact_controller_confirmation_inside_fence(tmp_path, monkeypatch, reply):
    world = World(tmp_path, monkeypatch)
    world.make(
        f'results_archive_root = "{tmp_path / "central"}"\n' + world.pool(),
        machines={"fleet-burst-1": IDLE},
        servers=[
            server(
                "101",
                "burst-1",
                created=paid_hour_ending(NOW),
                busy_at=NOW - timedelta(hours=3),
                seen_at=NOW - timedelta(minutes=2),
            )
        ],
    )
    ctx = context.build()
    client = replace(ctx, config=replace(ctx.config, results_archive_root=None, controller_host="controller"))
    fenced = set()
    take, release = ctx.fence.take, ctx.fence.release

    def take_fence(machine, op, ttl_s):
        refused = take(machine, op, ttl_s)
        if refused is None:
            fenced.add(op)
        return refused

    def release_fence(machine, op):
        fenced.discard(op)
        return release(machine, op)

    monkeypatch.setattr(ctx.fence, "take", take_fence)
    monkeypatch.setattr(ctx.fence, "release", release_fence)

    def remote(host, *, machine, server_id, final, **kwargs):
        assert host == "controller" and machine == "burst-1"
        assert server_id == "101" and final is True
        assert not world.deleted()
        # The delete gate has fenced the actual worker before requesting the
        # controller copy, so no new run may start in this gap.
        assert fenced
        if reply == "offline":
            raise controller.ControllerError("controller disconnected")
        result = world.cli("ingest", "--server-id", server_id, "--json", "--final", "--", machine)
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        if reply == "wrong-server":
            payload["server_id"] = "different-incarnation"
        return subprocess.CompletedProcess(["cassini", "fleet", "ingest"], 0, json.dumps(payload), "")

    monkeypatch.setattr(controller, "ingest", remote)
    done = reconcile.kill("burst-1", context=client, now=NOW)
    assert done.deleted is (reply == "ok")
    assert world.deleted() == (["101"] if reply == "ok" else [])
    if reply == "ok":
        assert "burst-1" in world.read()["ingested"]


def test_controller_ingest_refuses_reused_server_name(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    world.make(
        f'results_archive_root = "{tmp_path / "central"}"\n' + world.pool(),
        machines={"fleet-burst-1": IDLE},
        servers=[server("202", "burst-1")],
    )
    result = world.cli("ingest", "burst-1", "--server-id", "101", "--final", "--json")
    assert result.exit_code == 2
    assert "exact provider server ID" in json.loads(result.stdout)["outcome"]["why"]
    assert "ingested" not in world.read()


def test_controller_ingestion_launcher_uses_deployed_executable_without_shell_injection(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    world.make(machines={"fleet-burst-1": IDLE}, servers=[server("101", "burst-1")])
    machine = inventory.status(context.build(), now=NOW).machines[0].machine
    machine = replace(machine, name="burst-1; echo shell-injection")
    executable = tmp_path / "cassini-fleet" / ".venv" / "bin" / "cassini"
    executable.parent.mkdir(parents=True)
    executable.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        'assert sys.argv[1:] == ["fleet", "ingest", "--server-id", "101", "--json", "--final", "--", '
        '"burst-1; echo shell-injection"]\n'
        'print(json.dumps({"machine":sys.argv[-1],"server_id":"101","run_ids":["done"],'
        '"outcome":{"code":"done","reason":None,"why":None}}))\n'
    )
    executable.chmod(0o700)

    real_run = subprocess.run

    def local_process(argv, *args, **kwargs):
        kwargs["env"] = {**os.environ, "HOME": str(tmp_path)}
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(runtime, "on_host", lambda alias: True)
    monkeypatch.setattr(runtime.subprocess, "run", local_process)
    assert archive.ControllerIngestor("controller").ingest(machine, NOW, final=True) == ("done",)


@pytest.mark.parametrize(
    "field,value", [("results_dirs", ["../escape"]), ("log_path", "../escape"), ("finalized", "false")]
)
def test_authoritative_ingestion_rejects_malformed_ownership_declarations(disks, tmp_path, field, value):
    workdir, _ = seed(disks)
    path = workdir / manifest.MANIFEST_NAME
    raw = json.loads(path.read_text())
    raw[field] = value
    path.write_text(json.dumps(raw))
    with pytest.raises(ArchiveFailed, match="invalid completed-run artifact declaration"):
        store(tmp_path).ingest(WORKER, NOW)
    assert store(tmp_path).entries() == ()


def test_one_missing_historical_payload_does_not_prevent_other_runs_being_ingested(disks, tmp_path):
    bad, record = seed(disks, wid="aaa-missing")
    (bad / record.log_path).unlink()
    _, good = seed(disks, wid="zzz-finished", run_id="good")
    central = store(tmp_path)
    with pytest.raises(ArchiveFailed, match="missing declared artifacts"):
        central.ingest(WORKER, NOW)
    found = archive.find_run((tmp_path / "central",), good.wid, good.run_id)
    assert found and (found.path / good.log_path).exists()


@pytest.mark.parametrize("invalid_first", [True, False])
@pytest.mark.parametrize("displaced", [True, False])
def test_invalid_history_identity_does_not_starve_valid_run(disks, tmp_path, invalid_first, displaced):
    bad, record = seed(disks, wid="aaa-history" if invalid_first else "zzz-history", finalized=None)
    path = bad / manifest.MANIFEST_NAME
    raw = json.loads(path.read_text())
    raw["wid"] = "different-checkout"
    path.write_text(json.dumps(raw))
    if displaced:
        path = path.rename(bad / manifest.displaced_name(record.run_id))
    original = path.read_bytes()
    _, good = seed(disks, wid="zzz-finished" if invalid_first else "aaa-finished", run_id="good", finalized=None)
    central = store(tmp_path)
    with pytest.raises(ArchiveFailed, match="invalid completed-run identity"):
        central.ingest(WORKER, NOW)
    found = archive.find_run((tmp_path / "central",), good.wid, good.run_id)
    assert found and found.record == good
    assert (found.path / good.log_path).read_text() == "finished\n"
    assert len(central.entries()) == 1
    receipts = [json.loads(p.read_text()) for p in (tmp_path / "central/.ingested").glob("*.json")]
    assert [r["evidence"]["record"]["run_id"] for r in receipts] == [good.run_id]
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "invalid",
    ["not-row", "missing-key", "not-record", "absent-record", "unsafe-path", "wrong-root", "wrong-name", "bad-stamp"],
)
def test_invalid_inventory_row_is_reported_without_starving_valid_run(disks, tmp_path, monkeypatch, invalid):
    _, good = seed(disks)
    rows = archive.completed_runs(WORKER.ssh_alias)
    bad = json.loads(json.dumps(rows[0]))
    if invalid == "not-row":
        bad = None
    elif invalid == "missing-key":
        del bad["record"]
    elif invalid == "not-record":
        bad["record"] = None
    elif invalid == "absent-record":
        bad["record"] = {}
    elif invalid == "unsafe-path":
        bad["record"]["results_dirs"] = ["../escape"]
    elif invalid == "wrong-root":
        bad["root"] = "/unowned-root"
    elif invalid == "wrong-name":
        bad["name"] = "manifest-displaced-different-run.json"
    else:
        bad["stamp"] = "not-an-integer"
    monkeypatch.setattr(archive, "completed_runs", lambda _host: [bad, *rows])
    central = store(tmp_path)
    with pytest.raises(ArchiveFailed, match="invalid completed-run inventory"):
        central.ingest(WORKER, NOW)
    assert archive.find_run((tmp_path / "central",), good.wid, good.run_id) is not None
    assert len(central.entries()) == 1
    assert len(list((tmp_path / "central/.ingested").glob("*.json"))) == 1


def test_invalid_history_allows_retry_and_new_completion_under_real_retention(disks, tmp_path, monkeypatch):
    bad, _ = seed(disks, wid="aaa-history", finalized=None)
    path = bad / manifest.MANIFEST_NAME
    raw = json.loads(path.read_text())
    raw["wid"] = "different-checkout"
    path.write_text(json.dumps(raw))
    older, first = seed(disks, wid="middle-finished", run_id="first", finalized=None)
    os.utime(older / manifest.MANIFEST_NAME, ns=(10**9, 10**9))
    root = tmp_path / "central"
    cfg = tmp_path / "fleet.toml"
    cfg.write_text(
        f'archive_keep_runs = 1\nresults_archive_root = "{root}"\n[[machine]]\nname = "permanent"\nmax_runs = 1\n'
    )
    monkeypatch.delenv("CASSINI_FLEET_FAKE", raising=False)
    central = context.build(cfg).archiver(str(root))
    with pytest.raises(ArchiveFailed, match="invalid completed-run identity"):
        central.ingest(WORKER, NOW)
    assert archive.find_run((root,), first.wid, first.run_id) is not None
    receipt = next((root / ".ingested").glob("*.json"))
    original = receipt.read_bytes()
    newer, second = seed(disks, wid="zzz-finished", run_id="second", finalized=None)
    os.utime(newer / manifest.MANIFEST_NAME, ns=(2 * 10**9, 2 * 10**9))
    for _ in range(2):
        with pytest.raises(ArchiveFailed, match="invalid completed-run identity"):
            central.ingest(WORKER, NOW)
        assert archive.find_run((root,), second.wid, second.run_id) is not None
        assert archive.find_run((root,), first.wid, first.run_id) is None
        assert len(central.entries()) == 1
        assert len(list((root / ".ingested").glob("*.json"))) == 2
        assert receipt.read_bytes() == original


def test_all_invalid_inventory_fails_before_copy_or_retention(disks, tmp_path, monkeypatch):
    bad, _ = seed(disks)
    path = bad / manifest.MANIFEST_NAME
    raw = json.loads(path.read_text())
    raw["wid"] = "different-checkout"
    path.write_text(json.dumps(raw))
    central = store(tmp_path)

    def untouched(*args, **kwargs):
        pytest.fail("an entirely invalid inventory must not copy or prune payloads")

    monkeypatch.setattr(central, "_retain_payloads", untouched)
    monkeypatch.setattr(sync, "rsync_pull_tree", untouched)
    with pytest.raises(ArchiveFailed, match="invalid completed-run identity"):
        central.ingest(WORKER, NOW)
    assert central.entries() == ()
    assert not (tmp_path / "central/.ingested").exists()


@pytest.mark.parametrize("invalid", ["identity", "provisional"])
def test_final_inventory_refusal_survives_valid_publication(disks, tmp_path, invalid):
    bad, record = seed(disks, wid="aaa-history", finalized=False if invalid == "provisional" else None)
    if invalid == "identity":
        manifest.write(str(bad), replace(record, wid="different-checkout"))
    _, good = seed(disks, wid="zzz-finished", run_id="good")
    central = store(tmp_path)
    with pytest.raises(
        ArchiveFailed, match="still provisional" if invalid == "provisional" else "invalid completed-run identity"
    ):
        central.ingest(WORKER, NOW, final=True)
    assert archive.find_run((tmp_path / "central",), good.wid, good.run_id) is not None
    assert archive.find_run((tmp_path / "central",), record.wid, record.run_id) is None
    assert len(central.entries()) == 1


def test_invalid_history_keeps_fenced_reclaim_refused_after_valid_publication(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    bad, record = seed(disks, worker=worker, wid="aaa-history", finalized=None)
    manifest.write(str(bad), replace(record, wid="different-checkout"))
    _, good = seed(disks, worker=worker, wid="zzz-finished", run_id="good")
    world = World(tmp_path, monkeypatch)
    world.make(
        f'results_archive_root = "{tmp_path / "central"}"\n' + world.pool(),
        machines={worker.ssh_alias: IDLE},
        servers=[
            server(
                "101",
                "burst-1",
                created=paid_hour_ending(NOW),
                busy_at=NOW - timedelta(hours=3),
                seen_at=NOW - timedelta(minutes=2),
            )
        ],
    )
    ctx = replace(context.build(), archiver=lambda path: archive.RsyncArchiver(Path(path)))
    done = reconcile.reconcile(context=ctx, now=NOW, apply=True)
    assert done.failed and world.deleted() == []
    assert archive.find_run((tmp_path / "central",), good.wid, good.run_id) is not None


@pytest.mark.parametrize("provisioning", [False, True])
@pytest.mark.parametrize("executed", [None, 0])
def test_failed_slice_without_report_is_a_completed_ingestible_record(disks, tmp_path, provisioning, executed):
    workdir, record = seed(disks, root=model.SLICE_ROOT, kind=labels.Kind.TEST.value)
    (workdir / lifecycle.slice_report_name(record.run_id)).unlink()
    assert supervisor._executed_count(str(workdir), run_id=record.run_id, slice_suite="unit", results_dirs=()) is None
    record = replace(
        record,
        exit_code=1,
        results_dirs=(),
        log_path=None,
        executed=executed,
        provisioning_error="could not start pytest" if provisioning else None,
    )
    manifest.write(str(workdir), record)
    central = store(tmp_path)
    assert central.ingest(WORKER, NOW, final=True) == (record.run_id,)
    with archive.open_run((tmp_path / "central",), record.wid, record.run_id) as found:
        assert found and found.record == record
        assert not (found.path / lifecycle.slice_report_name(record.run_id)).exists()
    absent = [f"{Path(model.SLICE_ROOT).name}/{record.wid}/{lifecycle.slice_report_name(record.run_id)}"]
    entry = central.entries()[0]
    assert json.loads((Path(entry.path) / archive.COMPLETE_FILE).read_text())["missing_artifacts"] == absent
    receipt = next((tmp_path / "central" / ".ingested").iterdir())
    assert json.loads(receipt.read_text())["missing_artifacts"] == absent


@pytest.mark.parametrize("exit_code,executed", [(0, 1), (1, 1)])
def test_missing_slice_report_is_refused_when_the_record_proves_it_was_produced(disks, tmp_path, exit_code, executed):
    workdir, record = seed(disks, root=model.SLICE_ROOT, kind=labels.Kind.TEST.value)
    (workdir / lifecycle.slice_report_name(record.run_id)).unlink()
    manifest.write(str(workdir), replace(record, exit_code=exit_code, executed=executed))
    with pytest.raises(ArchiveFailed, match="missing declared artifacts"):
        store(tmp_path).ingest(WORKER, NOW)
    assert store(tmp_path).entries() == ()


@pytest.mark.parametrize("artifact", ["result-directory", "supervisor-log", "slice-report"])
def test_artifact_shapes_are_verified_before_publication(disks, tmp_path, artifact):
    workdir, record = seed(disks, root=model.SLICE_ROOT, kind=labels.Kind.TEST.value)
    if artifact == "result-directory":
        path = workdir / "test-results" / record.results_dirs[0]
        (path / "report.json").unlink()
        path.rmdir()
        path.write_text("a regular file is not a report directory")
    else:
        name = record.log_path if artifact == "supervisor-log" else lifecycle.slice_report_name(record.run_id)
        path = workdir / name
        path.unlink()
        path.mkdir()
    with pytest.raises(ArchiveFailed):
        store(tmp_path).ingest(WORKER, NOW)
    assert store(tmp_path).entries() == ()


def test_failed_no_report_slice_does_not_block_fenced_reclaim(disks, tmp_path, monkeypatch):
    worker = replace(WORKER, name="burst-1", ssh_alias="fleet-burst-1", kind=Kind.EPHEMERAL, pool="burst")
    workdir, record = seed(disks, worker=worker, root=model.SLICE_ROOT, kind=labels.Kind.TEST.value)
    (workdir / lifecycle.slice_report_name(record.run_id)).unlink()
    record = replace(record, exit_code=1, executed=0, results_dirs=(), log_path=None)
    manifest.write(str(workdir), record)
    (disks / worker.ssh_alias / model.RUN_ROOT.lstrip("/")).mkdir(parents=True)
    world = World(tmp_path, monkeypatch)
    world.make(
        f'results_archive_root = "{tmp_path / "central"}"\n' + world.pool(),
        machines={worker.ssh_alias: IDLE},
        servers=[
            server(
                "101",
                "burst-1",
                created=paid_hour_ending(NOW),
                busy_at=NOW - timedelta(hours=3),
                seen_at=NOW - timedelta(minutes=2),
            )
        ],
    )
    ctx = replace(context.build(), archiver=lambda path: archive.RsyncArchiver(Path(path)))
    done = reconcile.reconcile(context=ctx, now=NOW, apply=True)
    assert not done.failed and world.deleted() == ["101"]
    found = archive.find_run((tmp_path / "central",), record.wid, record.run_id)
    assert found and found.record.exit_code == 1


def _crash_staging(task_root: str, phase: str):
    patch = pytest.MonkeyPatch()
    _route_disks(Path(task_root) / "boxes", patch)
    if phase == "partial":
        copy = sync.rsync_pull_tree

        def copy_then_die(*args, **kwargs):
            assert copy(*args, **kwargs) is None
            os.kill(os.getpid(), signal.SIGKILL)

        patch.setattr(sync, "rsync_pull_tree", copy_then_die)
    else:
        rename = os.replace

        def die_before_publish(source, destination):
            if Path(source).is_dir() and Path(source).name.startswith(".ingest-"):
                os.kill(os.getpid(), signal.SIGKILL)
            return rename(source, destination)

        patch.setattr(os, "replace", die_before_publish)
    store(Path(task_root)).ingest(WORKER, NOW)


def _dead_stage(tmp_path, phase):
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from tests.test_completed_run_ingestion import _crash_staging; "
            "_crash_staging(sys.argv[1], sys.argv[2])",
            str(tmp_path),
            phase,
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert child.returncode == -signal.SIGKILL, child.stderr
    return next((tmp_path / "central").glob(".ingest-*"))


def test_source_loss_after_sigkill_discards_partial_staging_with_durable_accounting(disks, tmp_path):
    _, record = seed(disks)
    stage = _dead_stage(tmp_path, "partial")
    shutil.rmtree(disks / WORKER.ssh_alias)
    central = store(tmp_path)
    recovered = central.recover_staging(NOW)
    assert recovered.discarded == (record.run_id,) and not recovered.published and not recovered.errors
    assert recovered.pending == 0 and not stage.exists() and central.entries() == ()
    assert not list((tmp_path / "central" / ".ingested").iterdir())
    account = next((tmp_path / "central" / ".ingestion-failures").iterdir())
    evidence = json.loads(account.read_text())
    assert evidence["attempts"] == 1 and evidence["abandoned_bytes"] > 0
    assert evidence["source"] == WORKER.ssh_alias and evidence["discarded_at"]
    assert evidence["evidence"]["identity"][-1] == record.run_id
    assert central.recover_staging(NOW).discarded == ()


def test_applied_scan_recovers_staging_after_the_source_disappears_from_inventory(disks, tmp_path, monkeypatch):
    _, record = seed(disks)
    stage = _dead_stage(tmp_path, "partial")
    shutil.rmtree(disks / WORKER.ssh_alias)
    world = World(tmp_path, monkeypatch)
    world.make(f'results_archive_root = "{tmp_path / "central"}"\n')
    ctx = replace(context.build(), archiver=lambda path: archive.RsyncArchiver(Path(path)))
    done = reconcile.reconcile(context=ctx, now=NOW, apply=True)
    assert not done.failed and not done.fleet.machines and not stage.exists()
    assert done.ingestion_recovery.discarded == (record.run_id,)
    assert wire.reconciled(done)["ingestion_recovery"]["discarded"] == [record.run_id]
    assert wire.reconciled(done)["ingestion_recovery"]["remaining_stages"] == 0


def test_source_loss_after_completed_stage_sigkill_recovers_payload_without_source(disks, tmp_path):
    _, record = seed(disks)
    _dead_stage(tmp_path, "complete")
    shutil.rmtree(disks / WORKER.ssh_alias)
    central = store(tmp_path)
    recovered = central.recover_staging(NOW)
    assert recovered.published == (record.run_id,) and not recovered.discarded and not recovered.errors
    found = archive.find_run((tmp_path / "central",), record.wid, record.run_id)
    assert found and (found.path / "test-results" / record.results_dirs[0] / "report.json").exists()
    assert len(list((tmp_path / "central" / ".ingested").iterdir())) == 1
    assert central.recover_staging(NOW).published == ()


def test_stage_cleanup_respects_a_live_process_holding_the_original_identity_lock(disks, tmp_path):
    seed(disks)
    stage = _dead_stage(tmp_path, "partial")
    key = stage.name.removeprefix(".ingest-")
    dest = stage.parent / f"run-{key}"
    script = (
        "import sys; from pathlib import Path; from cassini.fleet import archive; "
        "held=archive._sole_copy(Path(sys.argv[1])); held.__enter__(); "
        "print('held',flush=True); sys.stdin.read(1); held.__exit__(None,None,None)"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(dest)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "held"
        recovered = store(tmp_path).recover_staging(NOW)
        assert recovered.busy == (key,) and recovered.pending == 1 and stage.exists()
        assert not recovered.discarded and not recovered.published
    finally:
        child.communicate("x", timeout=20)
    assert child.returncode == 0
    assert store(tmp_path).recover_staging(NOW).discarded


def test_interrupted_cleanup_does_not_double_count_failed_attempts(disks, tmp_path, monkeypatch):
    seed(disks)
    stage = _dead_stage(tmp_path, "partial")
    rmtree = archive.shutil.rmtree

    def fail_stage(path, *args, **kwargs):
        if Path(path) == stage:
            raise OSError("cleanup interrupted after durable accounting")
        return rmtree(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(archive.shutil, "rmtree", fail_stage)
        first = store(tmp_path).recover_staging(NOW)
    assert first.errors and stage.exists()
    account = next((tmp_path / "central" / ".ingestion-failures").iterdir())
    before = json.loads(account.read_text())
    assert before["attempts"] == 1 and "discarded_at" not in before
    assert store(tmp_path).recover_staging(NOW).discarded
    after = json.loads(account.read_text())
    assert after["attempts"] == 1 and after["abandoned_bytes"] == before["abandoned_bytes"]
    assert after["discarded_at"]


def test_unknown_or_provisional_staging_is_reported_and_preserved(disks, tmp_path):
    seed(disks)
    stage = _dead_stage(tmp_path, "partial")
    marker = stage / archive.STAGE_FILE
    raw = json.loads(marker.read_text())
    raw["evidence"]["record"]["finalized"] = False
    marker.write_text(json.dumps(raw))
    recovered = store(tmp_path).recover_staging(NOW)
    assert recovered.errors and recovered.pending == 1 and stage.exists()
    assert not recovered.discarded and not recovered.published
    marker.unlink()
    assert store(tmp_path).recover_staging(NOW).errors and stage.exists()


def _many_stages(disks, tmp_path):
    import hashlib

    seed(disks)
    original = _dead_stage(tmp_path, "partial")
    ordered = [original]
    for number in range(1, archive.STAGING_BATCH + 2):
        started = json.loads((original / archive.STAGE_FILE).read_text())
        started["evidence"]["identity"][2] = f"interrupted-{number}"
        started["evidence"]["record"]["run_id"] = f"interrupted-{number}"
        key = hashlib.sha256(json.dumps(started["evidence"]["identity"]).encode()).hexdigest()
        stage = original.parent / f".ingest-{key}"
        shutil.copytree(original, stage)
        (stage / archive.STAGE_FILE).write_text(json.dumps(started))
        ordered.append(stage)
    for number, stage in enumerate(ordered, start=1):
        os.utime(stage, ns=(number, number))
    return ordered


def test_staging_cleanup_is_bounded_and_oldest_first(disks, tmp_path):
    ordered = _many_stages(disks, tmp_path)
    first = store(tmp_path).recover_staging(NOW)
    assert len(first.discarded) == archive.STAGING_BATCH and first.pending == 2 and not first.errors
    assert all(not path.exists() for path in ordered[: archive.STAGING_BATCH])
    assert all(path.exists() for path in ordered[archive.STAGING_BATCH :])
    second = store(tmp_path).recover_staging(NOW)
    assert len(second.discarded) == 2 and second.pending == 0


def test_protected_staging_cannot_starve_later_abandoned_transfers(disks, tmp_path):
    ordered = _many_stages(disks, tmp_path)
    for path in ordered[: archive.STAGING_BATCH]:
        marker = path / archive.STAGE_FILE
        raw = json.loads(marker.read_text())
        raw["evidence"]["record"]["finalized"] = False
        marker.write_text(json.dumps(raw))
    first = store(tmp_path).recover_staging(NOW)
    assert len(first.errors) == archive.STAGING_BATCH and not first.discarded
    assert all(path.exists() for path in ordered)
    second = store(tmp_path).recover_staging(NOW)
    assert len(second.discarded) == 2 and second.pending == archive.STAGING_BATCH
    assert all(path.exists() for path in ordered[: archive.STAGING_BATCH])


def _bounded_backfill(task_root: str):
    import resource

    from tests.test_fleet_run_retention import entry

    path = Path(task_root)
    patch = pytest.MonkeyPatch()
    disks = path / "boxes"
    _route_disks(disks, patch)
    root = path / "central"
    legacy = entry(root, "legacy-server-metadata")
    peaks = []

    cfg = path / "fleet.toml"
    cfg.write_text(
        f'archive_keep_runs = 1\nresults_archive_root = "{root}"\n[[machine]]\nname = "permanent"\nmax_runs = 1\n'
    )
    patch.delenv("CASSINI_FLEET_FAKE", raising=False)
    ctx = context.build(cfg)
    retain = ctx.run_retention.retain

    def counted_retention(roots, keep, *, apply, alive):
        peaks.append(len(archive.RsyncArchiver(root).entries()))
        return retain(roots, keep, apply=apply, alive=alive)

    patch.setattr(ctx.run_retention, "retain", counted_retention)
    central = ctx.archiver(str(root))
    _soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, hard))
    for batch in range(2):
        for number in range(batch * 40, (batch + 1) * 40):
            work, _record = seed(disks, run_id=f"run-{number}", wid=f"project-{number}")
            os.utime(work / manifest.MANIFEST_NAME, ns=((number + 1) * 10**9, (number + 1) * 10**9))
        assert len(central.ingest(WORKER, NOW)) == 40
        assert len(central.entries()) == 2 and legacy.exists()
    assert max(peaks) <= 3
    assert len(list((root / ".ingested").iterdir())) == 80
    # Simulate an older process crashing after payload removal but before
    # envelope removal. Startup cleanup must not first open all 2*40 locks.
    for number in range(40):
        seed(disks, run_id=f"crash-{number}", wid=f"crash-{number}")
    assert len(archive.RsyncArchiver(root).ingest(WORKER, NOW)) == 40
    for found in archive.RsyncArchiver(root).entries():
        marker = json.loads((Path(found.path) / archive.MARKER_FILE).read_text())
        identity = marker.get("ingestion", {}).get("evidence", {}).get("identity", [])
        if identity and identity[2].startswith("crash-"):
            shutil.rmtree(Path(found.path) / Path(identity[0]).name / identity[1])
    assert len(archive.RsyncArchiver(root).entries()) == 42
    assert not run_retention.retain((root,), 1, apply=True).deferred
    assert len(central.entries()) == 2 and legacy.exists()
    assert len(list((root / ".ingested").iterdir())) == 120
    print(
        json.dumps(
            {
                "fd_limit": 64,
                "first_backfill": 40,
                "repeated_history": 80,
                "keep": 1,
                "peak_envelopes_including_legacy": max(peaks),
                "retained_envelopes": len(central.entries()),
                "abandoned_empty_envelopes": 40,
                "receipts": 120,
            }
        )
    )


def test_first_backfill_and_repeated_retention_bound_envelopes_under_low_fd_limit(tmp_path):
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from tests.test_completed_run_ingestion import _bounded_backfill; "
            "_bounded_backfill(sys.argv[1])",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert child.returncode == 0, child.stderr
    proof = json.loads(child.stdout)
    assert proof == {
        "fd_limit": 64,
        "first_backfill": 40,
        "repeated_history": 80,
        "keep": 1,
        "peak_envelopes_including_legacy": 3,
        "retained_envelopes": 2,
        "abandoned_empty_envelopes": 40,
        "receipts": 120,
    }


def test_actual_count_retention_preserves_reader_and_removes_only_expired_own_envelope(disks, tmp_path):
    _, old = seed(disks, run_id="old", wid="one")
    central = store(tmp_path)
    central.ingest(WORKER, NOW)
    _, new = seed(disks, run_id="new", wid="two")
    central.ingest(WORKER, NOW)
    with archive.open_run((tmp_path / "central",), old.wid, old.run_id) as held:
        assert held
        deferred = run_retention.retain((tmp_path / "central",), 1, apply=True)
        assert deferred.deferred and len(central.entries()) == 2
    retained = run_retention.retain((tmp_path / "central",), 1, apply=True)
    assert retained.removed == (old.run_id,)
    assert len(central.entries()) == 1
    assert archive.find_run((tmp_path / "central",), new.wid, new.run_id)
    assert len(list((tmp_path / "central" / ".ingested").iterdir())) == 2
    assert central.ingest(WORKER, NOW) == ()


def test_root_writer_serialization_bounds_concurrent_backfills_before_transport(disks, tmp_path, monkeypatch):
    seed(disks)
    root = tmp_path / "central"
    root.mkdir()
    script = (
        "import sys; from pathlib import Path; from cassini.fleet import archive; "
        "held=archive._sole_copy(Path(sys.argv[1])/archive.INGESTION_LOCK_NAME); held.__enter__(); "
        "print('held',flush=True); sys.stdin.read(1); held.__exit__(None,None,None)"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(root)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "held"
        monkeypatch.setattr(
            controller, "read_completed_inventory", lambda *a, **k: pytest.fail("competing backfill reached transport")
        )
        with pytest.raises(archive.ArchiveBusy):
            store(tmp_path).ingest(WORKER, NOW)
        assert store(tmp_path).recover_staging(NOW).busy == ("archive writer",)
    finally:
        child.communicate("x", timeout=20)
    assert child.returncode == 0


def test_staged_completion_is_durable_only_after_payload_sync_finishes(disks, tmp_path, monkeypatch):
    seed(disks)
    sync_tree, write = archive._sync_tree, fsutil.write_atomically
    steps = []

    def sync_payload(stage):
        assert not (stage / archive.COMPLETE_FILE).exists()
        sync_tree(stage)
        steps.append("payload durable")

    def write_record(path, content, **kwargs):
        if Path(path).name == archive.COMPLETE_FILE and Path(path).parent.name.startswith(".ingest-"):
            assert steps == ["payload durable"]
            assert kwargs.get("fsync") is True
            assert json.loads(content)["durable_payload"] is True
            steps.append("completion durable")
        return write(path, content, **kwargs)

    monkeypatch.setattr(archive, "_sync_tree", sync_payload)
    monkeypatch.setattr(fsutil, "write_atomically", write_record)
    assert store(tmp_path).ingest(WORKER, NOW) == ("run-one",)
    assert steps == ["payload durable", "completion durable"]


def test_failed_payload_sync_cannot_be_recovered_as_completed_after_source_loss(disks, tmp_path, monkeypatch):
    _, record = seed(disks)

    def interrupted_sync(stage):
        assert not (stage / archive.COMPLETE_FILE).exists()
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(archive, "_sync_tree", interrupted_sync)
        with pytest.raises(KeyboardInterrupt):
            store(tmp_path).ingest(WORKER, NOW)
    shutil.rmtree(disks / WORKER.ssh_alias)
    recovered = store(tmp_path).recover_staging(NOW)
    assert recovered.discarded == (record.run_id,) and not recovered.published and not recovered.errors
    assert store(tmp_path).entries() == ()
    assert not list((tmp_path / "central" / ".ingested").iterdir())


def test_staging_without_a_durable_completion_witness_is_preserved_and_reported(disks, tmp_path):
    seed(disks)
    stage = _dead_stage(tmp_path, "complete")
    path = stage / archive.COMPLETE_FILE
    record = json.loads(path.read_text())
    record.pop("durable_payload")
    path.write_text(json.dumps(record))
    recovered = store(tmp_path).recover_staging(NOW)
    assert recovered.errors and not recovered.published and not recovered.discarded and stage.exists()
