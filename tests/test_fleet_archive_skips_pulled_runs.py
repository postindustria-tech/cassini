"""A run whose client pulled its results leaves those files out of the
archive (cassini-9rx5.45).

The archive copied every run's results before a delete, because nothing on
the server said which ones `cassini run` had already brought home
(cassini-9rx5.44). Now the client's pull, once it has landed completely,
writes a marker on the server naming the run, and the archive leaves out
that run's own pulled files: its result directories and a slice's report.
Runs of one worktree share one run directory, so the choice is per run,
never per directory.

A marker is the client's word only. The archive leaves a result directory
out when the record the run itself wrote on the server, its manifest or the
copy taken aside when a later run displaced it, names that directory too
(cassini-2i57.12). A marker that names a directory its run never claimed
proves nothing, and its run is copied whole: the review's probe found a
well-formed marker of one run dropping a sibling run's unpulled results
(TQ-02).

The server is a directory tree here. Every ssh and rsync the code runs is
rewritten at the subprocess boundary to reach that tree on this machine:
`host:/srv/...` becomes `boxes/<host>/srv/...`, and a remote command runs in
a local bash with the same paths rewritten. So the pull, the marker, and the
archive's copy are the real code and the real rsync, end to end.

    a pull that landed marks its run on the server, named by run id     marker
    a failed, partial, or local pull marks nothing                      marker
    a marker that cannot be written never fails the run                 marker
    the archive leaves out only the marked run's pulled files           archive
    a marker naming a stamp its run never claimed leaves out nothing    archive
    a marker whose run left no record of its own leaves out nothing     archive
    a marker of the wrong form leaves out nothing                       archive
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from cassini import lifecycle, main, manifest, model, results, supervisor
from cassini.labels import NS
from tests import capabilities
from tests.fleet_world import World
from tests.test_fleet_archive_results import (
    _copied,
    _idle_server,
    _on_this_machine,
    _source_and_caches,
    _write,
    rsync_archive,
)
from tests.test_model import daemon_at

HOST = "fleet-burst-1"
FIRST_STAMP = "innet_221126_0900"
SECOND_STAMP = "innet_221126_1000"


def _marker(root: Path, run_id: str) -> Path:
    """Where `run_id`'s marker sits in the run root `root`, by the name
    results.py gives it: no test spells the marker's name or its keys, so
    one renamed in results.py cannot leave a test asserting on a file
    nothing writes or reads (thin review of cassini-2i57.12)."""
    return root / results.pull_marker_name(run_id)


def _proven(root: Path, run_id: str) -> results.PullMarker:
    """`run_id`'s marker as the archive reads it, proven by its run's own
    record. Every test that tampers with a marker starts from this, so a
    marker the reader cannot read fails the test instead of passing every
    "leaves out nothing" assertion for the wrong reason."""
    marker = results.read_pull_marker(_marker(root, run_id))
    assert marker is not None, f"{run_id}'s marker does not read as proven before the tampering"
    return marker


def _rewrite(root: Path, marker: results.PullMarker, **fields: object) -> None:
    """Write `marker`, with `fields` changed, back to its run's file, through
    the record's own serialisation."""
    _marker(root, marker.run_id).write_text(replace(marker, **fields).to_json())


@pytest.fixture
def boxes(tmp_path, monkeypatch) -> Path:
    """Each server's disk at boxes/<host>; ssh and rsync reach it there."""
    root = tmp_path / "boxes"
    real_run = subprocess.run
    remote = re.compile(r"(?<![\w/.-])/srv/")

    def run(argv, *args, **kwargs):
        if isinstance(argv, list) and argv and argv[0] == "rsync":
            argv = _on_this_machine(argv, root)
        elif isinstance(argv, list) and argv[:1] == ["ssh"]:
            host, cmd = argv[-2], argv[-1]
            argv = ["bash", "-c", remote.sub(f"{root / host}/srv/", cmd)]
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    rsync_archive(monkeypatch)
    monkeypatch.setenv("CASSINI_LOCAL", "0")
    monkeypatch.setenv("REMOTE_TEST_HOST", HOST)
    return root


@pytest.fixture
def worktree(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "worktree"
    root.mkdir()
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
    return root


def _srv(boxes: Path) -> Path:
    return boxes / HOST / "srv"


def _finished(run_id: str, wid: str) -> model.RunState:
    """A supervisor that has exited: reconcile() takes its not-live path."""
    obs = model.Observation(
        {
            "State": {
                "Running": False,
                "StartedAt": "2026-11-23T10:00:00.000000000Z",
                "ExitCode": 0,
                "FinishedAt": "2026-11-23T10:05:00.000000000Z",
            },
            "Config": {
                "Labels": {
                    f"{NS}.owner": "cassini",
                    f"{NS}.role": "supervisor",
                    f"{NS}.wid": wid,
                    f"{NS}.run-id": run_id,
                }
            },
        }
    )
    return model.RunState(observed_at=daemon_at("2026-11-23T10:06:00.000000000Z"), containers=(obs,))


def _full_run(run_dir: Path, run_id: str, stamp: str) -> None:
    """A finished full run as its supervisor leaves it on the server: its
    own result directory, its record, its log, and the worktree's coverage."""
    for rel in (
        f"test-results/{stamp}/e2e.json",
        f"test-results/{stamp}/e2e/junit.xml",
        "coverage.json",
        "htmlcov/index.html",
        supervisor.supervisor_log_name(run_id),
    ):
        _write(run_dir / rel, json.dumps({"summary": {"total": 3, "passed": 3}}) if rel.endswith("e2e.json") else "x\n")
    manifest.write(
        str(run_dir),
        manifest.Manifest(
            run_id=run_id, wid=run_dir.name, suites=("e2e",), exit_code=0, executed=3, results_dirs=(stamp,)
        ),
    )
    _source_and_caches(run_dir)


def _slice(run_dir: Path, run_id: str) -> None:
    """A finished `cassini test` slice: its junit report, record, and log."""
    for rel in (lifecycle.slice_report_name(run_id), supervisor.supervisor_log_name(run_id)):
        _write(run_dir / rel)
    manifest.write(
        str(run_dir),
        manifest.Manifest(run_id=run_id, wid=run_dir.name, suites=(), exit_code=0, executed=1, kind="test"),
    )
    _source_and_caches(run_dir)


def _pull(run_dir: Path, run_id: str) -> main.ReconcileReport:
    """What `cassini run` does once its run has finished: reconcile it, which
    pulls its results from the server."""
    return main.reconcile(
        capabilities.observer(),
        run_dir.name,
        f"/srv/{run_dir.parent.name}/{run_dir.name}",
        run=_finished(run_id, run_dir.name),
        requested_run_id=run_id,
    )


# --- the marker --------------------------------------------------------------


def test_a_full_run_pull_that_landed_marks_the_run_on_the_server(boxes, worktree):
    run_dir = _srv(boxes) / "sa-runs" / "wt-full"
    _full_run(run_dir, "run-1", FIRST_STAMP)

    report = _pull(run_dir, "run-1")

    assert report.state is main.ReconcileState.FINISHED
    assert (worktree / "test-results" / FIRST_STAMP / "e2e" / "junit.xml").is_file()
    marker = _marker(run_dir.parent, "run-1")
    assert marker.is_file(), f"no marker beside the run directory: {sorted(p.name for p in run_dir.parent.iterdir())}"
    record = _proven(run_dir.parent, "run-1")
    assert (record.run_id, record.run_dir, record.results_dirs, record.slice_report) == (
        "run-1",
        "wt-full",
        (FIRST_STAMP,),
        None,
    )


def test_a_slice_pull_that_landed_marks_its_report(boxes, worktree):
    run_dir = _srv(boxes) / "sa-tests" / "wt-slice"
    _slice(run_dir, "run-3")

    _pull(run_dir, "run-3")

    record = _proven(run_dir.parent, "run-3")
    assert (record.run_id, record.results_dirs, record.slice_report) == (
        "run-3",
        (),
        lifecycle.slice_report_name("run-3"),
    )


def test_a_partial_pull_marks_nothing_even_where_an_earlier_poll_left_a_copy(boxes, worktree):
    """One file of the run's results the pull cannot read: rsync copies the
    rest and exits 23. An earlier status of the live run left part of the
    directory locally, so the directory is there; the pull still did not
    land."""
    run_dir = _srv(boxes) / "sa-runs" / "wt-full"
    _full_run(run_dir, "run-1", FIRST_STAMP)
    _write(worktree / "test-results" / FIRST_STAMP / "e2e.json", json.dumps({"summary": {"total": 1}}))
    unreadable = run_dir / "test-results" / FIRST_STAMP / "e2e" / "junit.xml"
    os.chmod(unreadable, 0)
    try:
        _pull(run_dir, "run-1")
    finally:
        os.chmod(unreadable, 0o644)

    assert (worktree / "test-results" / FIRST_STAMP).is_dir()
    assert not _marker(run_dir.parent, "run-1").exists()


def test_a_run_whose_results_are_gone_from_the_server_marks_nothing(boxes, worktree):
    run_dir = _srv(boxes) / "sa-runs" / "wt-full"
    _full_run(run_dir, "run-1", FIRST_STAMP)
    for path in sorted((run_dir / "test-results").rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    (run_dir / "test-results").rmdir()

    _pull(run_dir, "run-1")

    assert not _marker(run_dir.parent, "run-1").exists()


def test_a_slice_whose_report_did_not_land_marks_nothing(boxes, worktree):
    run_dir = _srv(boxes) / "sa-tests" / "wt-slice"
    _slice(run_dir, "run-3")
    (run_dir / lifecycle.slice_report_name("run-3")).unlink()

    _pull(run_dir, "run-3")

    assert not _marker(run_dir.parent, "run-3").exists()


def test_a_pull_on_the_workload_host_itself_marks_nothing(boxes, worktree, monkeypatch):
    """The client's copy is on the same disk as the server's: nothing was
    brought anywhere a delete of the server would spare."""
    run_dir = _srv(boxes) / "sa-runs" / "wt-full"
    _full_run(run_dir, "run-1", FIRST_STAMP)
    monkeypatch.setenv("CASSINI_LOCAL", "1")

    main.reconcile(
        capabilities.observer(), "wt-full", str(run_dir), run=_finished("run-1", "wt-full"), requested_run_id="run-1"
    )

    assert (worktree / "test-results" / FIRST_STAMP).is_dir()
    assert not _marker(run_dir.parent, "run-1").exists()


def test_a_marker_that_cannot_be_written_never_fails_the_run(boxes, worktree, capsys):
    run_dir = _srv(boxes) / "sa-runs" / "wt-full"
    _full_run(run_dir, "run-1", FIRST_STAMP)
    os.chmod(run_dir.parent, 0o555)
    try:
        report = _pull(run_dir, "run-1")
    finally:
        os.chmod(run_dir.parent, 0o755)

    assert report.state is main.ReconcileState.FINISHED and report.exit_code == 0
    assert not _marker(run_dir.parent, "run-1").exists()
    assert "pull record" in capsys.readouterr().err


# --- the archive -------------------------------------------------------------


def _archived_run_dir(entry: Path, root: str, name: str) -> set[str]:
    return {path.removeprefix(f"{root}/{name}/") for path in _copied(entry) if path.startswith(f"{root}/{name}/")}


def test_kill_leaves_out_the_pulled_runs_own_files_and_keeps_the_unpulled_run_beside_it(
    world: World, boxes, worktree, tmp_path
):
    """run-1 finished and its client pulled it; run-2 of the same worktree
    finished after it and nobody pulled it. They share wt-full."""
    run_dir = _srv(boxes) / "sa-runs" / "wt-full"
    _full_run(run_dir, "run-1", FIRST_STAMP)
    _pull(run_dir, "run-1")
    _full_run(run_dir, "run-2", SECOND_STAMP)
    slice_dir = _srv(boxes) / "sa-tests" / "wt-slice"
    _slice(slice_dir, "run-3")
    _pull(slice_dir, "run-3")
    root = tmp_path / "archive"
    _idle_server(world, root)

    result = world.cli("kill", "burst-1")

    assert result.exit_code == 0, result.output
    entry = root / "burst-1-101"
    full = _archived_run_dir(entry, "sa-runs", "wt-full")
    assert not any(path.startswith(f"test-results/{FIRST_STAMP}") for path in full), sorted(full)
    assert {
        f"test-results/{SECOND_STAMP}/e2e.json",
        f"test-results/{SECOND_STAMP}/e2e/junit.xml",
        manifest.MANIFEST_NAME,
        manifest.displaced_name("run-1"),
        supervisor.supervisor_log_name("run-1"),
        supervisor.supervisor_log_name("run-2"),
        "coverage.json",
        "htmlcov/index.html",
    } <= full, sorted(full)
    sliced = _archived_run_dir(entry, "sa-tests", "wt-slice")
    assert lifecycle.slice_report_name("run-3") not in sliced
    assert {manifest.MANIFEST_NAME, supervisor.supervisor_log_name("run-3")} <= sliced
    assert _marker(entry / "sa-runs", "run-1").is_file(), "the entry records what it left out"


def test_reconciles_delete_leaves_out_a_pulled_run_too(world: World, boxes, worktree, tmp_path):
    run_dir = _srv(boxes) / "sa-runs" / "wt-full"
    _full_run(run_dir, "run-1", FIRST_STAMP)
    _pull(run_dir, "run-1")
    _write(_srv(boxes) / "sa-tests" / ".keep")
    root = tmp_path / "archive"
    _idle_server(world, root)

    assert world.cli("reconcile", "--apply", "--json").exit_code == 0
    full = _archived_run_dir(root / "burst-1-101", "sa-runs", "wt-full")
    assert manifest.MANIFEST_NAME in full
    assert not any(path.startswith(f"test-results/{FIRST_STAMP}") for path in full), sorted(full)


def test_kill_says_a_pulled_runs_files_are_left_out(world: World, boxes, worktree, tmp_path):
    run_dir = _srv(boxes) / "sa-runs" / "wt-full"
    _full_run(run_dir, "run-1", FIRST_STAMP)
    _write(_srv(boxes) / "sa-tests" / ".keep")
    root = tmp_path / "archive"
    _idle_server(world, root)

    result = world.cli("kill", "burst-1")

    assert result.exit_code == 0, result.output
    flat = " ".join(result.stdout.split())
    assert "whether or not" not in flat
    assert "client already pulled" in flat


@pytest.mark.parametrize(
    "listed",
    [
        pytest.param([SECOND_STAMP], id="instead of its own"),
        pytest.param([FIRST_STAMP, SECOND_STAMP], id="beside its own"),
    ],
)
def test_a_marker_naming_a_stamp_its_run_never_claimed_leaves_out_nothing(
    world: World, boxes, worktree, tmp_path, listed
):
    """The review's probe (TQ-02): run-1 pulled, run-2 of the same worktree
    finished after it and nobody pulled it, and run-1's marker names
    run-2's stamp. Its form is right; only run-2's record claims that
    stamp, so the marker proves nothing and both runs are copied."""
    run_dir = _srv(boxes) / "sa-runs" / "wt-full"
    _full_run(run_dir, "run-1", FIRST_STAMP)
    _pull(run_dir, "run-1")
    _full_run(run_dir, "run-2", SECOND_STAMP)
    _rewrite(run_dir.parent, _proven(run_dir.parent, "run-1"), results_dirs=tuple(listed))
    _write(_srv(boxes) / "sa-tests" / ".keep")
    root = tmp_path / "archive"
    _idle_server(world, root)

    result = world.cli("kill", "burst-1")

    assert result.exit_code == 0, result.output
    full = _archived_run_dir(root / "burst-1-101", "sa-runs", "wt-full")
    assert f"test-results/{SECOND_STAMP}/e2e/junit.xml" in full, sorted(full)
    assert f"test-results/{FIRST_STAMP}/e2e/junit.xml" in full, sorted(full)


def _no_record(run_dir: Path) -> None:
    (run_dir / manifest.MANIFEST_NAME).unlink()


def _taken_by_another_run_with_no_copy(run_dir: Path) -> None:
    """A later run took the slot, and nothing kept run-1's record aside, as
    a supervisor from before displaced records (cassini-98i4) leaves it."""
    _full_run(run_dir, "run-2", SECOND_STAMP)
    (run_dir / manifest.displaced_name("run-1")).unlink()


def _rewritten(**fields: object):
    def tamper(run_dir: Path) -> None:
        path = run_dir / manifest.MANIFEST_NAME
        record = {**json.loads(path.read_text()), **fields}
        path.write_text(json.dumps({key: value for key, value in record.items() if value is not None}))

    return tamper


@pytest.mark.parametrize(
    "unproven",
    [
        pytest.param(_no_record, id="no record at all"),
        pytest.param(_taken_by_another_run_with_no_copy, id="another run's record and no copy of its own"),
        pytest.param(_rewritten(run_id=""), id="a record that names no run"),
        pytest.param(_rewritten(results_dirs=None), id="a record from before it named its directories"),
    ],
)
def test_a_marker_whose_run_left_no_record_of_its_own_leaves_out_nothing(
    world: World, boxes, worktree, tmp_path, unproven
):
    """The marker is right, but nothing the run wrote on the server backs
    it: the run is copied whole. A record from before manifests named
    their result directories (cassini-8aob), or one whose run id is empty,
    proves no directory."""
    run_dir = _srv(boxes) / "sa-runs" / "wt-full"
    _full_run(run_dir, "run-1", FIRST_STAMP)
    _pull(run_dir, "run-1")
    _proven(run_dir.parent, "run-1")
    unproven(run_dir)
    _write(_srv(boxes) / "sa-tests" / ".keep")
    root = tmp_path / "archive"
    _idle_server(world, root)

    result = world.cli("kill", "burst-1")

    assert result.exit_code == 0, result.output
    full = _archived_run_dir(root / "burst-1-101", "sa-runs", "wt-full")
    assert f"test-results/{FIRST_STAMP}/e2e/junit.xml" in full, sorted(full)


def test_a_slice_marker_whose_run_left_no_record_keeps_its_report(world: World, boxes, worktree, tmp_path):
    slice_dir = _srv(boxes) / "sa-tests" / "wt-slice"
    _slice(slice_dir, "run-3")
    _pull(slice_dir, "run-3")
    _proven(slice_dir.parent, "run-3")
    (slice_dir / manifest.MANIFEST_NAME).unlink()
    _write(_srv(boxes) / "sa-runs" / ".keep")
    root = tmp_path / "archive"
    _idle_server(world, root)

    assert world.cli("kill", "burst-1").exit_code == 0
    sliced = _archived_run_dir(root / "burst-1-101", "sa-tests", "wt-slice")
    assert lifecycle.slice_report_name("run-3") in sliced, sorted(sliced)


@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param({"results_dirs": ("innet_*",)}, id="a wildcard"),
        pytest.param({"results_dirs": ("..",)}, id="a parent directory"),
        pytest.param({"results_dirs": ("a/b",)}, id="a nested path"),
        pytest.param({"run_dir": "*"}, id="every run directory"),
        pytest.param({"slice_report": lifecycle.slice_report_name("run-9")}, id="another run's report"),
        pytest.param({"run_id": "run-9"}, id="another run id than its name"),
    ],
)
def test_a_marker_of_the_wrong_form_leaves_out_nothing(world: World, boxes, worktree, tmp_path, tamper):
    """Each case changes one field of run-1's real marker, through the
    record, and writes it back to run-1's own file."""
    run_dir = _srv(boxes) / "sa-runs" / "wt-full"
    _full_run(run_dir, "run-1", FIRST_STAMP)
    _pull(run_dir, "run-1")
    proven = _proven(run_dir.parent, "run-1")
    _marker(run_dir.parent, "run-1").write_text(replace(proven, **tamper).to_json())
    _write(_srv(boxes) / "sa-tests" / ".keep")
    root = tmp_path / "archive"
    _idle_server(world, root)

    assert world.cli("kill", "burst-1").exit_code == 0
    full = _archived_run_dir(root / "burst-1-101", "sa-runs", "wt-full")
    assert f"test-results/{FIRST_STAMP}/e2e/junit.xml" in full, sorted(full)


def test_an_unreadable_marker_leaves_out_nothing(world: World, boxes, worktree, tmp_path):
    run_dir = _srv(boxes) / "sa-runs" / "wt-full"
    _full_run(run_dir, "run-1", FIRST_STAMP)
    whole = results.PullMarker(run_id="run-1", run_dir="wt-full", results_dirs=(FIRST_STAMP,), slice_report=None)
    _write(_marker(run_dir.parent, "run-1"), whole.to_json())
    _proven(run_dir.parent, "run-1")  # whole, it would leave the stamp out
    _write(_marker(run_dir.parent, "run-1"), whole.to_json()[: len(whole.to_json()) // 2])
    _write(_srv(boxes) / "sa-tests" / ".keep")
    root = tmp_path / "archive"
    _idle_server(world, root)

    assert world.cli("kill", "burst-1").exit_code == 0
    full = _archived_run_dir(root / "burst-1-101", "sa-runs", "wt-full")
    assert f"test-results/{FIRST_STAMP}/e2e/junit.xml" in full, sorted(full)
