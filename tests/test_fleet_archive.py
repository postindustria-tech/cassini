"""The results archive before every deletion (cassini-9rx5.5).

Results, manifests, and supervisor logs live only on a temporary server.
Before `cassini fleet reconcile --apply` or `cassini fleet kill` deletes one,
the fleet copies its run directories to the archive root `[pool]
archive_root` names, and a copy that did not complete keeps the server.

The CLI tests drive the real commands against a `CASSINI_FLEET_FAKE` world,
whose FakeArchiver stands in for the copy at its port: the world file records
every copy, failed copy, and deletion in order, so a test can assert that the
copy came first. The last tests drive the rsync adapter itself with the
transport replaced at cassini/sync.py's seam, so no test reaches a host.

    every deletion that can have results behind it copies first   reconcile / kill
    a failed copy keeps the server, blocked                        blocked
    a pool without an archive root is refused at configuration     configuration
    kill --force still copies; only --force --no-archive skips it  kill
    a server never seen is deleted without a copy: no run was ever
    placed on a server that never gave a complete reading          provisioning
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from cassini import sync
from cassini.fleet.domain import CloudServer, Pool, ephemeral_machine
from tests.fleet_world import BUSY, IDLE, WITNESS, WITNESS_READS, World, code, paid_hour_ending, pool, server

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
ROOT = "/srv/fleet-archive"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _decisions(payload: dict) -> dict[str, dict]:
    return {d["name"]: d for d in payload["decisions"]}


def _idle_past_timeout(world: World, config: str | None = None, **extra) -> World:
    now = _now()
    return world.make(
        config if config is not None else pool(),
        {"fleet-burst-1": IDLE},
        [server("101", "burst-1", created=paid_hour_ending(now), busy_at=now - 3 * HOUR, seen_at=now - 2 * MINUTE)],
        **extra,
    )


def _fail(name: str, reason: str = "rsync exited 255: ssh: connect to host fleet-burst-1 port 22: timed out") -> dict:
    return {"archive": {"fail": {name: reason}}}


# --- reconcile ---------------------------------------------------------------


def test_a_server_due_for_deletion_is_archived_then_deleted_only_with_apply(world):
    _idle_past_timeout(world)

    dry = _decisions(world.json("reconcile"))["burst-1"]
    assert (dry["verdict"]["action"], dry["verdict"]["archive_first"], dry["archived"], dry["blocked"]) == (
        "delete",
        True,
        None,
        None,
    )
    assert world.read().get("archived") is None, "a dry run copied"
    assert world.deleted() == []

    result = world.cli("reconcile", "--apply", "--json")
    assert result.exit_code == 0, result.output
    decision = _decisions(json.loads(result.stdout))["burst-1"]
    assert (code(decision), decision["archived"]) == ("done", f"{ROOT}/burst-1-101")
    assert world.read()["events"] == ["archive 101", "delete 101"]
    assert world.read()["archived"] == [
        {"name": "burst-1", "id": "101", "alias": "fleet-burst-1", "dest": f"{ROOT}/burst-1-101"}
    ]


def test_an_unreachable_server_seen_before_is_archived_before_it_is_deleted(world):
    now = _now()
    world.make(
        WITNESS + pool(),
        {**WITNESS_READS, "fleet-burst-1": {"unreachable": "ssh: connect timed out"}},
        [server("101", "burst-1", created=now - 5 * HOUR, busy_at=now - 2 * HOUR, seen_at=now - 61 * MINUTE)],
    )
    assert world.cli("reconcile", "--apply").exit_code == 0
    assert world.read()["events"] == ["archive 101", "delete 101"]


def test_a_failed_archive_leaves_the_server_in_place_and_reported_blocked(world):
    reason = "rsync exited 23: some files could not be transferred"
    _idle_past_timeout(world, **_fail("burst-1", reason))

    result = world.cli("reconcile", "--apply", "--json")
    assert result.exit_code == 1, result.output
    decision = _decisions(json.loads(result.stdout))["burst-1"]
    assert decision["verdict"]["action"] == "delete"
    assert code(decision) == "blocked"
    assert reason in decision["blocked"]
    assert world.deleted() == []
    assert "burst-1" in world.servers()

    text = world.cli("reconcile", "--apply")
    assert text.exit_code == 1
    assert "blocked" in text.stdout and reason in text.stdout.replace("\n", "")
    assert world.deleted() == []

    status = {m["name"]: m for m in world.json("status")["machines"]}["burst-1"]
    assert reason in status["blocked"]


def test_a_later_copy_that_completes_unblocks_the_deletion(world):
    _idle_past_timeout(world, **_fail("burst-1"))
    assert world.cli("reconcile", "--apply").exit_code == 1
    raw = world.read()
    raw["archive"] = {}
    world.path.write_text(json.dumps(raw))

    assert world.cli("reconcile", "--apply").exit_code == 0
    assert world.deleted() == ["101"]


def test_without_an_archive_root_the_pool_is_refused_and_no_server_is_deleted(world):
    """A pool with nowhere to copy results to could delete none of the
    servers that hold them, so the configuration is refused by name before
    any command acts on it (cassini-9rx5.17)."""
    _idle_past_timeout(world, pool(archive=None))

    for args in (("reconcile", "--apply", "--json"), ("status",), ("kill", "burst-1", "--force")):
        result = world.cli(*args)
        assert result.exit_code == 2, (args, result.output)
        assert "archive_root" in result.stderr, args
    assert world.deleted() == []
    assert world.read().get("archived") is None


def test_a_server_never_seen_is_deleted_without_a_copy(world):
    """No complete reading ever: placement never put a run on it, so there
    is nothing to copy, and an ssh copy of a server that never booted would
    block the provisioning timeout forever. The archive is configured; the
    event log shows it was not used. It goes with no copy only when the
    gate reads its box empty (cassini-2i57.9), as a world with no boxes
    reads every box."""
    now = _now()
    world.make(WITNESS + pool(), WITNESS_READS, [server("101", "burst-1", created=now - 16 * MINUTE)])
    result = world.cli("reconcile", "--apply", "--json")
    assert result.exit_code == 0, result.output
    decision = _decisions(json.loads(result.stdout))["burst-1"]
    assert (decision["verdict"]["rule"], decision["verdict"]["no_copy_if_empty"], code(decision)) == (
        "provisioning",
        True,
        "done",
    )
    assert world.read()["events"] == ["delete 101"]


def test_a_kept_server_is_never_copied(world):
    now = _now()
    world.make(pool(), {"fleet-burst-1": BUSY}, [server("101", "burst-1", created=now - 5 * HOUR)])
    assert world.cli("reconcile", "--apply").exit_code == 0
    assert world.read().get("archived") is None


# --- kill --------------------------------------------------------------------


def test_kill_archives_first(world):
    _idle_past_timeout(world)
    result = world.cli("kill", "burst-1")
    assert result.exit_code == 0, result.output
    assert f"{ROOT}/burst-1-101" in result.stdout
    assert world.read()["events"] == ["archive 101", "delete 101"]


def test_kill_refuses_when_the_copy_fails_and_names_the_way_out(world):
    _idle_past_timeout(world, **_fail("burst-1"))
    result = world.cli("kill", "burst-1")
    assert result.exit_code == 1
    assert "timed out" in result.output and "--no-archive" in result.output
    assert world.deleted() == []


def test_kill_force_still_archives_an_unreachable_server(world):
    now = _now()
    world.make(
        pool(),
        {"fleet-burst-1": {"unreachable": "ssh: connect timed out"}},
        [server("101", "burst-1", created=now - 5 * HOUR, seen_at=now - 5 * MINUTE)],
        **_fail("burst-1"),
    )
    forced = world.cli("kill", "burst-1", "--force")
    assert forced.exit_code == 1
    assert "--no-archive" in forced.output
    assert world.deleted() == []


def test_kill_force_no_archive_is_the_only_path_that_deletes_without_a_copy(world):
    _idle_past_timeout(world, **_fail("burst-1"))
    # A copy that failed is a mutation that failed (1); --no-archive without
    # --force is refused before anything is tried (2).
    for args, expected in (
        (("kill", "burst-1"), 1),
        (("kill", "burst-1", "--force"), 1),
        (("kill", "burst-1", "--no-archive"), 2),
    ):
        refused = world.cli(*args)
        assert refused.exit_code == expected, (args, refused.output)
        assert world.deleted() == [], args

    deleted = world.cli("kill", "burst-1", "--force", "--no-archive")
    assert deleted.exit_code == 0, deleted.output
    assert "without" in deleted.stdout
    assert world.deleted() == ["101"]
    assert world.read().get("archived") is None


def test_kill_no_archive_without_force_is_refused_before_anything_happens(world):
    _idle_past_timeout(world)
    result = world.cli("kill", "burst-1", "--no-archive")
    assert result.exit_code == 2
    assert "--force" in result.output
    assert world.read().get("events") is None


# --- configuration -----------------------------------------------------------


@pytest.mark.parametrize("value", ['""', "3", "[]"], ids=["empty", "number", "list"])
def test_an_invalid_archive_root_is_a_configuration_error(world, value):
    world.make(pool(archive=None) + f"archive_root = {value}\n", {}, [])
    result = world.cli("status")
    assert result.exit_code == 2
    assert "archive_root" in result.stderr


def test_status_shows_the_archive_root(world):
    world.make(pool(), {}, [])
    assert world.json("status")["pools"][0]["archive_root"] == ROOT


# --- the rsync adapter, with the transport replaced at sync.py's seam --------


def _machine(name: str = "burst-1", server_id: str = "101"):
    pool = Pool(name="burst", max_servers=1, runs_per_server=1, server_types=("x",), locations=("y",), image="z")
    server = CloudServer(server_id, name, "ccx63", "hel1", "running", _now() - HOUR)
    return ephemeral_machine(server, pool)


def test_the_rsync_archiver_copies_both_run_roots_under_the_servers_name_and_id(tmp_path, monkeypatch):
    from cassini.fleet import archive

    calls = []

    def pull(host: str, remote_dir: str, local_dir: str, **_: object) -> str | None:
        calls.append((host, remote_dir, local_dir))
        Path(local_dir).mkdir(parents=True, exist_ok=True)
        return None

    monkeypatch.setattr(sync, "rsync_pull_tree", pull)
    dest = archive.RsyncArchiver(tmp_path).archive(_machine(), _now())
    assert dest == str(tmp_path / "burst-1-101")
    # Each root twice: its pull markers, then its results (cassini-9rx5.45).
    assert calls == [
        ("fleet-burst-1", "/srv/sa-runs", str(tmp_path / "burst-1-101" / "sa-runs")),
        ("fleet-burst-1", "/srv/sa-runs", str(tmp_path / "burst-1-101" / "sa-runs")),
        ("fleet-burst-1", "/srv/sa-tests", str(tmp_path / "burst-1-101" / "sa-tests")),
        ("fleet-burst-1", "/srv/sa-tests", str(tmp_path / "burst-1-101" / "sa-tests")),
    ]


def test_a_failed_rsync_copy_raises_is_remembered_and_is_cleared_by_a_later_one(tmp_path, monkeypatch):
    from cassini.fleet import archive
    from cassini.fleet.ports import ArchiveFailed

    outcome = {"/srv/sa-tests": "rsync exited 23: permission denied"}
    monkeypatch.setattr(sync, "rsync_pull_tree", lambda host, remote, local, **_: outcome.get(remote))
    archiver = archive.RsyncArchiver(tmp_path)
    machine = _machine()
    with pytest.raises(ArchiveFailed, match="permission denied"):
        archiver.archive(machine, _now())
    assert "permission denied" in (archiver.last_failure(machine) or "")
    assert archiver.last_failure(_machine("burst-2", "102")) is None

    outcome.clear()
    archiver.archive(machine, _now())
    assert archiver.last_failure(machine) is None


def test_rsync_pull_tree_addresses_the_host_it_is_given_and_reports_a_failed_exit(tmp_path, monkeypatch):
    """The fleet copies from many servers in one process, so the host is an
    argument, never runtime's process-wide REMOTE_TEST_HOST."""
    monkeypatch.setenv("REMOTE_TEST_HOST", "somewhere-else")
    seen = []

    def run(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 23, "", "rsync: opendir failed\nrsync error: some files (code 23)\n")

    monkeypatch.setattr(subprocess, "run", run)
    error = sync.rsync_pull_tree("fleet-burst-1", "/srv/sa-runs", str(tmp_path / "sa-runs"))
    assert error is not None and "23" in error and "some files" in error
    (argv,) = seen
    assert argv[0] == "rsync"
    assert argv[-2:] == ["fleet-burst-1:/srv/sa-runs/", f"{tmp_path / 'sa-runs'}/"]
    assert not any("somewhere-else" in a for a in argv)

    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))
    assert sync.rsync_pull_tree("fleet-burst-1", "/srv/sa-runs", str(tmp_path / "sa-runs")) is None


def test_the_archive_reads_the_servers_run_roots_as_root(tmp_path, monkeypatch):
    """A run's containers write its results under subordinate uids the login
    user cannot read, and rsync exits 23 on the first such file, so a copy
    as sacirunner fails and blocks the deletion. The server side runs as
    root through sacirunner's passwordless sudo; `-n` makes a sudo that
    would ask for a password fail at once instead of waiting."""
    from cassini.fleet import archive

    seen = []

    def run(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    archive.RsyncArchiver(tmp_path).archive(_machine(), _now())

    # Two per root: its pull markers, then its results (cassini-9rx5.45).
    assert len(seen) == 4
    for argv in seen:
        assert argv[0] == "rsync"
        assert "--rsync-path=sudo -n rsync" in argv
        assert argv[-2].startswith("fleet-burst-1:/srv/")


def test_a_plain_tree_pull_runs_rsync_as_the_login_user(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **kw: seen.append(argv) or subprocess.CompletedProcess(argv, 0, "", "")
    )
    sync.rsync_pull_tree("fleet-burst-1", "/srv/sa-runs", str(tmp_path / "sa-runs"))
    assert not any(a.startswith("--rsync-path") for a in seen[0])
