"""What the results archive keeps, and for how long (cassini-9rx5.44).

`cassini fleet kill` copied 2.8 GB into the archive for 247 MB of results:
the copy took /srv/sa-runs and /srv/sa-tests whole, uv's cache, each run's
virtualenv, synced source, and mypy cache included, and nothing ever removed
an entry. The copy now takes each run directory's results only (less what a
run's client already pulled, tests/test_fleet_archive_skips_pulled_runs.py,
cassini-9rx5.45), and reconcile --apply removes an entry once its pool's
snapshot_retention_days have passed since its last copy.

A copy whose process stopped midway left what a finished one left: the
entry's start record and some of the results. Now a copy that completed
writes a completion record last, naming itself, and retention counts only a
copy whose completion or failure is on record (cassini-2i57.26): a stopped
copy is kept and reported as incomplete, and the server's next copy copies
again in full. An entry from before completion records keeps the old rule.

These tests drive the real CLI against a `CASSINI_FLEET_FAKE` world for the
provider and the probe, but with the rsync archive, not the fake one: every
server's disk is a directory tree here, and the real rsync copies it, its
remote end rewritten to that tree at cassini/sync.py's seam. So the include
and exclude rules are rsync's own, as a live copy applies them.

    kill and reconcile copy exactly the results of every run directory    contents
    each entry names its pool; reconcile prunes by that pool's retention  prune
    an unmarked entry keeps the longest retention of its root's pools     prune
    a copy that fails still keeps the server                              failure
    a finished copy records its completion, naming what it copied        completion
    a copy stopped midway reads incomplete, and retention keeps it       completion
    an entry from before completion records keeps the old schedule       completion
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from cassini import lifecycle, manifest, supervisor
from cassini.fleet import archive, context
from cassini.fleet.domain import CloudServer, Pool, ephemeral_machine
from cassini.fleet.ports import ArchiveFailed
from tests.fleet_world import IDLE, World, code, paid_hour_ending, pool, server

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
DAY = timedelta(days=1)

# `host:/path` on rsync's command line: the far end of a pull.
_REMOTE = re.compile(r"^(?P<host>[A-Za-z0-9][\w.-]*):(?P<path>/.*)$")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _on_this_machine(argv: list[str], boxes: Path) -> list[str]:
    """`argv` with its ssh transport taken out and each `host:/path` made
    the same path under boxes/<host>, so rsync copies a local tree with the
    same filter rules a live copy sends to the server."""
    out: list[str] = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
            continue
        if arg == "-e":
            skip = True
            continue
        if arg.startswith("--rsync-path="):
            continue
        remote = _REMOTE.match(arg)
        out.append(f"{boxes / remote['host']}{remote['path']}" if remote else arg)
    return out


@pytest.fixture
def boxes(tmp_path, monkeypatch) -> Path:
    """Each server's disk, at boxes/<ssh alias>, reached by the real rsync,
    and the fleet's archive the rsync one."""
    root = tmp_path / "boxes"
    real_run = subprocess.run

    def run(argv, *args, **kwargs):
        if isinstance(argv, list) and argv and argv[0] == "rsync":
            argv = _on_this_machine(argv, root)
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    rsync_archive(monkeypatch)
    return root


def rsync_archive(monkeypatch) -> None:
    """Every fleet context a command builds (context.build, cassini-2i57.5)
    archives with rsync, whatever world it names for the rest."""
    built = context.build

    def build(*args, **kwargs):
        return replace(built(*args, **kwargs), archiver=lambda path: archive.RsyncArchiver(Path(path).expanduser()))

    monkeypatch.setattr(context, "build", build)


def _write(path: Path, text: str = "x\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _full_run(run_dir: Path, run_id: str) -> set[str]:
    """A full run's directory as the supervisor leaves it. Returns the
    result files, relative to `run_dir`."""
    results = {
        "test-results/innet_221126_1000/e2e/junit.xml",
        "test-results/innet_221126_1000/logs/integration.log",
        "coverage.json",
        "htmlcov/index.html",
        "htmlcov/assets/style.css",
        manifest.MANIFEST_NAME,
        manifest.displaced_name(f"{run_id}-before"),
        supervisor.supervisor_log_name(run_id),
        supervisor.image_events_log_name(run_id),
    }
    for rel in results:
        _write(run_dir / rel)
    os.symlink(supervisor.supervisor_log_name(run_id), run_dir / supervisor.SUPERVISOR_LOG_NAME)
    _source_and_caches(run_dir)
    return results | {supervisor.SUPERVISOR_LOG_NAME}


def _slice(run_dir: Path, run_id: str) -> set[str]:
    """A `cassini test` slice's directory: no test-results, its junit report
    beside its manifest."""
    results = {
        lifecycle.slice_report_name(run_id),
        manifest.MANIFEST_NAME,
        supervisor.supervisor_log_name(run_id),
    }
    for rel in results:
        _write(run_dir / rel)
    os.symlink(supervisor.supervisor_log_name(run_id), run_dir / supervisor.SUPERVISOR_LOG_NAME)
    _source_and_caches(run_dir)
    return results | {supervisor.SUPERVISOR_LOG_NAME}


def _source_and_caches(run_dir: Path) -> None:
    """What a run directory also holds, and no archive needs: the synced
    source and tests, the repo, and every cache and virtualenv."""
    for rel in (
        ".venv/lib/python3.12/site-packages/x.py",
        ".tox/py312/bin/python",
        ".mypy_cache/3.12/app.data.json",
        ".pytest_cache/v/cache/lastfailed",
        ".ruff_cache/0.6/x",
        "node_modules/left-pad/index.js",
        "src/app/__init__.py",
        "src/app/__pycache__/__init__.cpython-312.pyc",
        "tests/test_app.py",
        "tests/test-results/old.xml",
        "pyproject.toml",
        ".git/HEAD",
    ):
        _write(run_dir / rel)


def _server_disk(boxes: Path, alias: str) -> set[str]:
    """One server's /srv with a full run and a slice, and the root-level
    caches. Returns the archive's expected files, relative to the entry."""
    srv = boxes / alias / "srv"
    _write(srv / "sa-runs" / ".uv-cache" / "archive-v0" / "wheel.whl")
    _write(srv / "sa-runs" / ".sa-manifests" / "wt-full")
    _write(srv / "sa-tests" / ".uv-cache" / "archive-v0" / "wheel.whl")
    expected = {f"sa-runs/wt-full/{rel}" for rel in _full_run(srv / "sa-runs" / "wt-full", "run-1")}
    expected |= {f"sa-runs/wt-second/{rel}" for rel in _full_run(srv / "sa-runs" / "wt-second", "run-2")}
    expected |= {f"sa-tests/wt-slice/{rel}" for rel in _slice(srv / "sa-tests" / "wt-slice", "run-3")}
    return expected


def _copied(entry: Path) -> set[str]:
    """Every file and link in an archive entry, but the archive's own
    records at its top."""
    return {
        str(path.relative_to(entry))
        for path in entry.rglob("*")
        if (path.is_file() or path.is_symlink()) and path.parent != entry
    }


def _idle_server(world: World, root: Path, **extra) -> World:
    now = _now()
    return world.make(
        pool(archive=str(root)),
        {"fleet-burst-1": IDLE},
        [server("101", "burst-1", created=paid_hour_ending(now), busy_at=now - 3 * HOUR, seen_at=now - 2 * MINUTE)],
        **extra,
    )


# --- what is copied ------------------------------------------------------------


def test_kill_copies_exactly_the_results_of_every_run_directory(world, boxes, tmp_path):
    root = tmp_path / "archive"
    expected = _server_disk(boxes, "fleet-burst-1")
    _idle_server(world, root)

    result = world.cli("kill", "burst-1")

    assert result.exit_code == 0, result.output
    assert world.deleted() == ["101"]
    entry = root / "burst-1-101"
    assert _copied(entry) == expected
    assert os.readlink(entry / "sa-runs" / "wt-full" / supervisor.SUPERVISOR_LOG_NAME) == (
        supervisor.supervisor_log_name("run-1")
    )
    assert "client already pulled" in " ".join(result.stdout.split()), "kill must say what the copy leaves out"


def test_reconciles_deletion_copies_exactly_the_results_of_every_run_directory(world, boxes, tmp_path):
    root = tmp_path / "archive"
    expected = _server_disk(boxes, "fleet-burst-1")
    _idle_server(world, root)

    result = world.cli("reconcile", "--apply", "--json")

    assert result.exit_code == 0, result.output
    assert world.deleted() == ["101"]
    assert _copied(root / "burst-1-101") == expected


def test_reconcile_says_it_archives_every_run_less_what_its_client_pulled(world, boxes, tmp_path):
    root = tmp_path / "archive"
    _server_disk(boxes, "fleet-burst-1")
    _idle_server(world, root)

    result = world.cli("reconcile", "--apply")

    assert result.exit_code == 0, result.output
    flat = " ".join(result.stdout.split())
    assert "burst-1-101" in flat
    assert "client already pulled" in flat


def test_no_cache_virtualenv_source_or_tests_reach_the_archive(world, boxes, tmp_path):
    root = tmp_path / "archive"
    _server_disk(boxes, "fleet-burst-1")
    _idle_server(world, root)

    assert world.cli("kill", "burst-1").exit_code == 0
    names = {part for path in _copied(root / "burst-1-101") for part in Path(path).parts}
    for absent in (".uv-cache", ".sa-manifests", ".venv", ".tox", ".mypy_cache", "node_modules", "src", "tests"):
        assert absent not in names, absent
    assert not list((root / "burst-1-101").rglob("pyproject.toml"))


def test_each_entry_names_its_pool(world, boxes, tmp_path):
    root = tmp_path / "archive"
    _server_disk(boxes, "fleet-burst-1")
    _idle_server(world, root)
    assert world.cli("kill", "burst-1").exit_code == 0

    world.make(pool(archive=str(root)), {}, [])
    entries = {e["entry"]: e for e in world.json("reconcile")["archive"]}

    assert entries["burst-1-101"]["pool"] == "burst"
    assert entries["burst-1-101"]["marked"] is True
    assert entries["burst-1-101"]["verdict"]["action"] == "keep"


# --- a copy that fails -----------------------------------------------------------


def test_a_copy_that_fails_still_keeps_the_server(world, boxes, tmp_path):
    """The slice root is missing on the server, so rsync exits 23 for it."""
    root = tmp_path / "archive"
    _server_disk(boxes, "fleet-burst-1")
    shutil.rmtree(boxes / "fleet-burst-1" / "srv" / "sa-tests")
    _idle_server(world, root)

    applied = world.cli("reconcile", "--apply", "--json")
    assert applied.exit_code == 1, applied.output
    decision = {d["name"]: d for d in json.loads(applied.stdout)["decisions"]}["burst-1"]
    assert code(decision) == "blocked"
    assert "/srv/sa-tests" in decision["blocked"]

    killed = world.cli("kill", "burst-1")
    assert killed.exit_code == 1
    assert "--no-archive" in killed.output
    assert world.deleted() == []


# --- pruning ---------------------------------------------------------------------


def _machine(name: str, server_id: str, pool: str = "burst"):
    pool_ = Pool(name=pool, max_servers=1, runs_per_server=1, server_types=("x",), locations=("y",), image="z")
    return ephemeral_machine(CloudServer(server_id, name, "ccx63", "hel1", "running", _now() - 30 * DAY), pool_)


def _copy_at(root: Path, boxes: Path, name: str, server_id: str, when: datetime, pool: str = "burst") -> Path:
    """An archive entry as the rsync archive writes it, copied at `when`."""
    machine = _machine(name, server_id, pool)
    _server_disk(boxes, machine.ssh_alias)
    return Path(archive.RsyncArchiver(root).archive(machine, when))


def _unmarked(root: Path, name: str, when: datetime) -> Path:
    """An entry copied before entries named their pool: the run roots and
    nothing else, last changed at `when`."""
    entry = root / name
    _write(entry / "sa-runs" / "wt-old" / manifest.MANIFEST_NAME)
    _write(entry / "sa-tests" / "wt-old" / manifest.MANIFEST_NAME)
    stamp = when.timestamp()
    for path in (entry / "sa-runs", entry / "sa-tests", entry):
        os.utime(path, (stamp, stamp))
    return entry


def _pools(root: Path, *retention_days: tuple[str, int]) -> str:
    return "".join(
        f"""
[[pool]]
name = "{name}"
max_servers = 3
runs_per_server = 2
server_types = ["ccx63"]
locations = ["hel1"]
image = "cassini-box"
ssh_keys = ["maintainer"]
archive_root = "{root}"
snapshot_retention_days = {days}
"""
        for name, days in retention_days
    )


def _archive(payload: dict) -> dict[str, dict]:
    return {e["entry"]: e for e in payload["archive"]}


def test_reconcile_apply_removes_an_entry_past_its_pools_retention_and_keeps_a_younger_one(world, boxes, tmp_path):
    root = tmp_path / "archive"
    now = _now()
    old = _copy_at(root, boxes, "burst-7", "107", now - 4 * DAY)
    young = _copy_at(root, boxes, "burst-8", "108", now - 2 * DAY)
    world.make(pool(archive=str(root)) + "snapshot_retention_days = 3\n", {}, [])

    dry = world.json("reconcile")
    planned = _archive(dry)
    assert (planned["burst-7-107"]["verdict"]["action"], code(planned["burst-7-107"])) == ("delete", None)
    assert planned["burst-8-108"]["verdict"]["action"] == "keep"
    assert old.is_dir() and young.is_dir(), "a dry run removed an archive entry"

    applied = world.cli("reconcile", "--apply", "--json")
    assert applied.exit_code == 0, applied.output
    done = _archive(json.loads(applied.stdout))
    assert code(done["burst-7-107"]) == "done"
    assert not old.exists()
    assert young.is_dir() and _copied(young)


def test_the_dry_run_names_the_entry_it_would_remove(world, boxes, tmp_path):
    root = tmp_path / "archive"
    old = _copy_at(root, boxes, "burst-7", "107", _now() - 15 * DAY)
    world.make(pool(archive=str(root)), {}, [])

    text = world.cli("reconcile")

    assert text.exit_code == 0, text.output
    flat = " ".join(text.stdout.split())
    assert "burst-7-107" in flat and "planned" in flat
    assert old.is_dir()


def test_each_marked_entry_is_kept_for_its_own_pools_retention(world, boxes, tmp_path):
    root = tmp_path / "archive"
    now = _now()
    burst = _copy_at(root, boxes, "burst-7", "107", now - 5 * DAY, pool="burst")
    spare = _copy_at(root, boxes, "spare-7", "207", now - 5 * DAY, pool="spare")
    world.make(_pools(root, ("burst", 3), ("spare", 10)), {}, [])

    assert world.cli("reconcile", "--apply").exit_code == 0

    assert not burst.exists()
    assert spare.is_dir()


def test_an_unmarked_entry_keeps_the_longest_retention_among_the_pools_sharing_its_root(world, boxes, tmp_path):
    root = tmp_path / "archive"
    now = _now()
    within = _unmarked(root, "burst-5-105", now - 5 * DAY)
    past = _unmarked(root, "burst-4-104", now - 11 * DAY)
    world.make(_pools(root, ("burst", 3), ("spare", 10)), {}, [])

    planned = _archive(world.json("reconcile"))
    assert (planned["burst-5-105"]["marked"], planned["burst-5-105"]["pool"]) == (False, None)
    assert planned["burst-5-105"]["verdict"]["action"] == "keep"
    assert planned["burst-4-104"]["verdict"]["action"] == "delete"

    assert world.cli("reconcile", "--apply").exit_code == 0
    assert within.is_dir()
    assert not past.exists()


def test_a_pool_with_its_own_root_does_not_lend_its_retention(world, boxes, tmp_path):
    root = tmp_path / "archive"
    past = _unmarked(root, "burst-4-104", _now() - 5 * DAY)
    world.make(_pools(root, ("burst", 3)) + _pools(tmp_path / "elsewhere", ("spare", 10)), {}, [])

    assert world.cli("reconcile", "--apply").exit_code == 0
    assert not past.exists()


def test_what_is_not_an_archive_entry_is_never_removed(world, boxes, tmp_path):
    """A root that also holds something else, a mistyped archive_root
    above all, loses nothing the archive did not write."""
    root = tmp_path / "archive"
    long_ago = (_now() - 60 * DAY).timestamp()
    notes = root / "notes"
    _write(notes / "todo.txt")
    stray = root / "loose.txt"
    _write(stray)
    for path in (notes / "todo.txt", notes, stray):
        os.utime(path, (long_ago, long_ago))
    world.make(pool(archive=str(root)), {}, [])

    applied = world.cli("reconcile", "--apply", "--json")

    assert applied.exit_code == 0, applied.output
    assert "notes" not in _archive(json.loads(applied.stdout))
    assert (notes / "todo.txt").is_file() and stray.is_file()


def test_an_entry_copied_again_during_the_run_is_not_removed(world, boxes, tmp_path):
    """Past its retention, the entry of a server reconcile deletes in the same
    run is copied to again first: the fresh copy stays. The server is listed
    when the entries are judged, so its entry is kept from the start (review
    of e57ba2f); remove()'s re-read would keep it too."""
    root = tmp_path / "archive"
    now = _now()
    entry = _copy_at(root, boxes, "burst-1", "101", now - 20 * DAY)
    world.make(
        pool(archive=str(root)),
        {"fleet-burst-1": IDLE},
        [server("101", "burst-1", created=paid_hour_ending(now), busy_at=now - 3 * HOUR, seen_at=now - 2 * MINUTE)],
    )

    applied = world.cli("reconcile", "--apply", "--json")

    assert applied.exit_code == 0, applied.output
    assert world.deleted() == ["101"]
    judged = _archive(json.loads(applied.stdout))["burst-1-101"]
    assert judged["verdict"]["action"] == "keep" and "still listed" in judged["verdict"]["reason"], judged
    assert entry.is_dir() and _copied(entry)


# --- from the review of e57ba2f -------------------------------------------------


def test_an_entry_of_a_server_still_listed_is_kept_past_its_retention(world, boxes, tmp_path):
    """A kill or a delete may be copying into a listed server's entry right
    now, outside reconcile's lock; removing it then could leave the server's
    results nowhere. The entry stays while the server does."""
    root = tmp_path / "archive"
    now = _now()
    entry = _copy_at(root, boxes, "burst-7", "107", now - 20 * DAY)
    world.make(
        pool(archive=str(root)) + "snapshot_retention_days = 3\n",
        {"fleet-burst-7": IDLE},
        [server("107", "burst-7", created=now - 30 * MINUTE, seen_at=now - 2 * MINUTE)],
    )

    applied = world.cli("reconcile", "--apply", "--json")

    assert applied.exit_code == 0, applied.output
    judged = _archive(json.loads(applied.stdout))["burst-7-107"]
    assert judged["verdict"]["action"] == "keep" and "still listed" in judged["verdict"]["reason"], judged
    assert entry.is_dir() and _copied(entry)


def test_an_entry_whose_copy_time_no_clock_can_read_is_kept_and_reconcile_goes_on(world, boxes, tmp_path):
    root = tmp_path / "archive"
    now = _now()
    bad = _copy_at(root, boxes, "burst-7", "107", now - 20 * DAY)
    # A completed copy names its time in both its start and its completion
    # record (cassini-2i57.26); rewritten in one alone, the entry would read
    # incomplete and be kept for that reason instead.
    for record in (archive.MARKER_FILE, archive.COMPLETE_FILE):
        data = json.loads((bad / record).read_text())
        data["copied_at"] = "9999-12-31T23:59:59+00:00"
        (bad / record).write_text(json.dumps(data))
    old = _copy_at(root, boxes, "burst-8", "108", now - 20 * DAY)
    world.make(pool(archive=str(root)) + "snapshot_retention_days = 3\n", {}, [])

    applied = world.cli("reconcile", "--apply", "--json")

    assert applied.exit_code == 0, applied.output
    judged = _archive(json.loads(applied.stdout))
    assert judged["burst-7-107"]["verdict"]["action"] == "keep", judged
    assert "cannot be read" in judged["burst-7-107"]["verdict"]["reason"], judged
    assert bad.is_dir() and not old.exists()


def test_an_entry_replaced_by_a_symlink_is_never_removed_or_followed(world, boxes, tmp_path):
    root = tmp_path / "archive"
    entry = _copy_at(root, boxes, "burst-7", "107", _now() - 20 * DAY)
    listed = archive.RsyncArchiver(root).entries()
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "sa-runs").mkdir(parents=True)
    os.chmod(elsewhere, 0o500)
    shutil.rmtree(entry)
    entry.symlink_to(elsewhere, target_is_directory=True)
    try:
        removed = archive.RsyncArchiver(root).remove(next(e for e in listed if e.name == "burst-7-107"))
        assert removed is False
        assert entry.is_symlink() and elsewhere.is_dir()
        assert stat.S_IMODE(elsewhere.stat().st_mode) == 0o500
    finally:
        os.chmod(elsewhere, 0o700)


# --- a copy's completion (cassini-2i57.26) ----------------------------------------


def _stop_at_third_rsync(monkeypatch) -> None:
    """The copy's process stops midway, as a Ctrl-C or a killed cron leaves
    it: at its third rsync, so the first run root's markers and results
    landed and the second root's did not. Its start record is written, and
    no failure is recorded: the process never got that far."""
    copying = subprocess.run
    calls: list[list[str]] = []

    def run(argv, *args, **kwargs):
        if isinstance(argv, list) and argv[:1] == ["rsync"]:
            calls.append(argv)
            if len(calls) == 3:
                raise KeyboardInterrupt
        return copying(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)


def _record(entry: Path, name: str) -> dict:
    return json.loads((entry / name).read_text())


def _stopped_copy(root: Path, boxes: Path, name: str, server_id: str, when: datetime, monkeypatch) -> Path:
    """An archive entry whose copy, started at `when`, stopped midway."""
    machine = _machine(name, server_id)
    if not (boxes / machine.ssh_alias).exists():
        _server_disk(boxes, machine.ssh_alias)
    with monkeypatch.context() as stopping:
        _stop_at_third_rsync(stopping)
        with pytest.raises(KeyboardInterrupt):
            archive.RsyncArchiver(root).archive(machine, when)
    return archive.destination(root, machine)


def test_a_finished_copy_records_its_completion_naming_what_it_copied(world, boxes, tmp_path):
    root = tmp_path / "archive"
    _server_disk(boxes, "fleet-burst-1")
    _idle_server(world, root)

    assert world.cli("kill", "burst-1").exit_code == 0

    entry = root / "burst-1-101"
    done = _record(entry, archive.COMPLETE_FILE)
    assert done["copied_at"] == _record(entry, archive.MARKER_FILE)["copied_at"], "it names the copy it completes"
    assert (done["server"], done["id"], done["pool"]) == ("burst-1", "101", "burst")
    assert done["roots"] == ["sa-runs", "sa-tests"]
    assert done["left_out"] == {"sa-runs": [], "sa-tests": []}
    assert _archive(world.json("reconcile"))["burst-1-101"]["copy"] == "complete"


def test_a_kill_stopped_midway_reads_incomplete_and_the_next_kill_copies_it_again(world, boxes, tmp_path, monkeypatch):
    """The server's next copy does not take the stopped one for done: it
    copies again in full, and only its own record completes the entry."""
    root = tmp_path / "archive"
    expected = _server_disk(boxes, "fleet-burst-1")
    _idle_server(world, root)
    entry = root / "burst-1-101"
    with monkeypatch.context() as stopping:
        _stop_at_third_rsync(stopping)
        stopped = world.cli("kill", "burst-1")

    assert stopped.exit_code != 0, stopped.output
    assert world.deleted() == []
    assert (entry / archive.MARKER_FILE).is_file() and not (entry / archive.FAILURE_FILE).exists()
    assert not (entry / archive.COMPLETE_FILE).exists()
    assert _archive(world.json("reconcile"))["burst-1-101"]["copy"] == "incomplete"

    assert world.cli("kill", "burst-1").exit_code == 0
    assert world.deleted() == ["101"]
    assert _copied(entry) == expected
    assert _record(entry, archive.COMPLETE_FILE)["copied_at"] == _record(entry, archive.MARKER_FILE)["copied_at"]
    assert _archive(world.json("reconcile"))["burst-1-101"]["copy"] == "complete"


def test_retention_keeps_a_copy_stopped_midway_and_removes_a_completed_one_as_old(world, boxes, tmp_path, monkeypatch):
    root = tmp_path / "archive"
    now = _now()
    completed = _copy_at(root, boxes, "burst-8", "108", now - 20 * DAY)
    stopped = _stopped_copy(root, boxes, "burst-7", "107", now - 20 * DAY, monkeypatch)
    world.make(pool(archive=str(root)) + "snapshot_retention_days = 3\n", {}, [])

    planned = _archive(world.json("reconcile"))
    assert (planned["burst-8-108"]["copy"], planned["burst-8-108"]["verdict"]["action"]) == ("complete", "delete")
    assert (planned["burst-7-107"]["copy"], planned["burst-7-107"]["verdict"]["action"]) == ("incomplete", "keep")
    assert "no completion" in planned["burst-7-107"]["verdict"]["reason"], planned["burst-7-107"]

    # Its server is not listed, so nothing can complete it: reported, and
    # reconcile exits 1 (the review of efee8c1); it is still kept.
    assert world.cli("reconcile", "--apply").exit_code == 1
    assert not completed.exists()
    assert stopped.is_dir() and _copied(stopped)


def test_an_older_completed_copy_does_not_complete_a_newer_one_that_stopped(world, boxes, tmp_path, monkeypatch):
    """Retention counts only completed copies: the record of the copy at 30
    days names that copy, not the one started at 20 days."""
    root = tmp_path / "archive"
    now = _now()
    entry = _copy_at(root, boxes, "burst-7", "107", now - 30 * DAY)
    assert _stopped_copy(root, boxes, "burst-7", "107", now - 20 * DAY, monkeypatch) == entry
    world.make(pool(archive=str(root)) + "snapshot_retention_days = 3\n", {}, [])

    planned = _archive(world.json("reconcile"))["burst-7-107"]
    assert (planned["copy"], planned["verdict"]["action"]) == ("incomplete", "keep"), planned

    # Stranded too, its server unlisted: reconcile exits 1 and keeps it.
    assert world.cli("reconcile", "--apply").exit_code == 1
    assert entry.is_dir()


def test_an_older_failed_copy_does_not_make_a_newer_one_that_stopped_read_failed(world, boxes, tmp_path, monkeypatch):
    """A failed entry ages out by its pool's retention; a stopped one does
    not. The failure record names the copy that failed."""
    root = tmp_path / "archive"
    now = _now()
    machine = _machine("burst-7", "107")
    _server_disk(boxes, machine.ssh_alias)
    slices = boxes / machine.ssh_alias / "srv" / "sa-tests"
    shutil.move(slices, tmp_path / "aside")
    with pytest.raises(ArchiveFailed):
        archive.RsyncArchiver(root).archive(machine, now - 30 * DAY)
    shutil.move(tmp_path / "aside", slices)
    entry = _stopped_copy(root, boxes, "burst-7", "107", now - 20 * DAY, monkeypatch)
    assert (entry / archive.FAILURE_FILE).is_file()
    world.make(pool(archive=str(root)) + "snapshot_retention_days = 3\n", {}, [])

    planned = _archive(world.json("reconcile"))["burst-7-107"]
    assert (planned["copy"], planned["verdict"]["action"]) == ("incomplete", "keep"), planned


def test_an_entry_from_before_completion_records_keeps_the_old_schedule(world, boxes, tmp_path):
    """Mixed versions: an archive before cassini-2i57.26 wrote a start record
    with no format field and never a completion record. Such an entry is
    pruned as before (the lead's decision, 2026-11-24)."""
    root = tmp_path / "archive"
    now = _now()
    old = _copy_at(root, boxes, "burst-7", "107", now - 20 * DAY)
    young = _copy_at(root, boxes, "burst-8", "108", now - 1 * DAY)
    for entry in (old, young):
        start = _record(entry, archive.MARKER_FILE)
        start.pop("format")
        (entry / archive.MARKER_FILE).write_text(json.dumps(start))
        (entry / archive.COMPLETE_FILE).unlink()
    world.make(pool(archive=str(root)) + "snapshot_retention_days = 3\n", {}, [])

    planned = _archive(world.json("reconcile"))
    assert (planned["burst-7-107"]["copy"], planned["burst-7-107"]["verdict"]["action"]) == ("legacy", "delete")
    assert (planned["burst-8-108"]["copy"], planned["burst-8-108"]["verdict"]["action"]) == ("legacy", "keep")

    assert world.cli("reconcile", "--apply").exit_code == 0
    assert not old.exists() and young.is_dir()


# --- from the review of efee8c1 ---------------------------------------------------


def _held_in_its_first_rsync(monkeypatch, thread: str) -> tuple[threading.Event, threading.Event]:
    """(inside, release): the copy running in the thread named `thread`
    stops at its first rsync, after its start record, sets `inside`, and
    goes on once `release` is set. Every other rsync runs as it would."""
    inside, release = threading.Event(), threading.Event()
    copying = subprocess.run

    def run(argv, *args, **kwargs):
        if (
            isinstance(argv, list)
            and argv[:1] == ["rsync"]
            and threading.current_thread().name == thread
            and not inside.is_set()
        ):
            inside.set()
            assert release.wait(timeout=120), "the test never released the held copy"
        return copying(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    return inside, release


def _in_a_thread(name: str, copy) -> tuple[threading.Thread, dict]:
    """Start `copy()` in a thread named `name`; its result or exception
    lands in the returned dict under "out"."""
    out: dict = {}

    def body() -> None:
        try:
            out["out"] = copy()
        except BaseException as exc:  # noqa: BLE001 -- handed back to the test
            out["out"] = exc

    thread = threading.Thread(target=body, name=name)
    thread.start()
    return thread, out


def test_two_copies_of_one_server_at_once_leave_a_complete_entry_and_the_second_is_refused(
    world, boxes, tmp_path, monkeypatch
):
    """A manual kill and the cron reconcile can copy one server at once.
    Copy A starts first and is still copying when copy B starts. Unserialised,
    B rewrote the one start record, finished first, and A, finishing last,
    wrote a completion record naming A beside a start record naming B: an
    entry incomplete for ever once its server is gone. Two real copies here,
    one in a thread: B is refused, saying why, and A completes the entry."""
    root = tmp_path / "archive"
    now = _now()
    machine = _machine("burst-7", "107")
    _server_disk(boxes, machine.ssh_alias)
    inside, release = _held_in_its_first_rsync(monkeypatch, "copy-a")
    first, a = _in_a_thread("copy-a", lambda: archive.RsyncArchiver(root).archive(machine, now - 2 * MINUTE))
    assert inside.wait(timeout=60)
    try:
        b = archive.RsyncArchiver(root).archive(machine, now - MINUTE)
    except ArchiveFailed as exc:
        b = exc
    finally:
        release.set()
        first.join(timeout=120)
    entry = archive.destination(root, machine)
    world.make(pool(archive=str(root)), {}, [])

    judged = _archive(world.json("reconcile"))["burst-7-107"]
    assert judged["copy"] == "complete", (judged, a, b)
    assert a["out"] == str(entry)
    assert isinstance(b, ArchiveFailed) and "another copy" in str(b), b
    assert _record(entry, archive.COMPLETE_FILE)["copied_at"] == _record(entry, archive.MARKER_FILE)["copied_at"]


def test_a_copy_whose_start_record_was_replaced_mid_copy_records_no_completion(world, boxes, tmp_path, monkeypatch):
    """Something outside the lock (an archive on another machine sharing
    the root, say) rewrote the start record while this copy ran. This copy
    can no longer say the entry holds a complete copy of anything, so it
    writes no completion record and the caller keeps the server."""
    root = tmp_path / "archive"
    now = _now()
    machine = _machine("burst-7", "107")
    _server_disk(boxes, machine.ssh_alias)
    inside, release = _held_in_its_first_rsync(monkeypatch, "copy-a")
    first, a = _in_a_thread("copy-a", lambda: archive.RsyncArchiver(root).archive(machine, now - 2 * MINUTE))
    assert inside.wait(timeout=60)
    entry = archive.destination(root, machine)
    start = _record(entry, archive.MARKER_FILE)
    start["copied_at"] = (now - MINUTE).isoformat()
    (entry / archive.MARKER_FILE).write_text(json.dumps(start))
    release.set()
    first.join(timeout=120)

    assert not (entry / archive.COMPLETE_FILE).exists(), _record(entry, archive.COMPLETE_FILE)
    assert isinstance(a["out"], ArchiveFailed), a


@pytest.mark.parametrize(
    "breaking",
    [
        pytest.param("completion", id="its completion record cannot be written"),
        pytest.param("rsync", id="an exception the copy did not expect"),
    ],
)
def test_an_exception_mid_copy_records_the_failure_naming_its_copy(world, boxes, tmp_path, monkeypatch, breaking):
    """A full disk, say: an OSError from writing a record, or any other
    exception after the start record, used to leave only the start record,
    and an entry whose server the snapshot path then deleted read
    incomplete for ever. The copy now records its failure, naming itself,
    and still raises. A BaseException (a Ctrl-C, a kill) leaves it
    incomplete, as tests above pin."""
    root = tmp_path / "archive"
    _server_disk(boxes, "fleet-burst-1")
    _idle_server(world, root)
    entry = root / "burst-1-101"
    if breaking == "completion":
        (entry / archive.COMPLETE_FILE).mkdir(parents=True)
    else:
        copying = subprocess.run
        calls: list[list[str]] = []

        def run(argv, *args, **kwargs):
            if isinstance(argv, list) and argv[:1] == ["rsync"]:
                calls.append(argv)
                if len(calls) == 2:
                    raise RuntimeError("the copy's transport broke")
            return copying(argv, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", run)

    killed = world.cli("kill", "burst-1")

    assert killed.exit_code != 0, killed.output
    assert world.deleted() == []
    failure = _record(entry, archive.FAILURE_FILE)
    assert failure["copied_at"] == _record(entry, archive.MARKER_FILE)["copied_at"], failure
    assert _archive(world.json("reconcile"))["burst-1-101"]["copy"] == "failed"


def test_reconcile_prints_an_incomplete_entry_whose_server_is_still_listed(world, boxes, tmp_path, monkeypatch):
    root = tmp_path / "archive"
    _server_disk(boxes, "fleet-burst-1")
    _idle_server(world, root)
    with monkeypatch.context() as stopping:
        _stop_at_third_rsync(stopping)
        assert world.cli("kill", "burst-1").exit_code != 0

    shown = world.cli("reconcile")

    assert shown.exit_code == 0, shown.output
    flat = " ".join(shown.stdout.split())
    assert f"archive {root / 'burst-1-101'}: incomplete copy" in flat, flat
    assert "not listed" not in flat
    assert _archive(world.json("reconcile"))["burst-1-101"]["server_listed"] is True


@pytest.mark.parametrize("apply", [pytest.param((), id="dry run"), pytest.param(("--apply",), id="apply")])
def test_an_incomplete_entry_whose_server_is_not_listed_is_reported_and_reconcile_exits_1(
    world, boxes, tmp_path, monkeypatch, apply
):
    """Nothing can complete it: its server is not in the listing, so no copy
    of it will run. Retention keeps it, and an operator decides."""
    root = tmp_path / "archive"
    stopped = _stopped_copy(root, boxes, "burst-7", "107", _now() - 20 * DAY, monkeypatch)
    world.make(pool(archive=str(root)) + "snapshot_retention_days = 3\n", {}, [])

    shown = world.cli("reconcile", *apply)

    assert shown.exit_code == 1, shown.output
    flat = " ".join(shown.stdout.split())
    assert f"archive {stopped}: incomplete copy" in flat and "not listed" in flat, flat
    judged = _archive(world.json("reconcile", *apply))["burst-7-107"]
    assert (judged["copy"], judged["server_listed"], judged["verdict"]["action"]) == ("incomplete", False, "keep"), (
        judged
    )
    assert stopped.is_dir() and _copied(stopped)
