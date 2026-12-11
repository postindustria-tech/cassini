"""Reconcile's apply lock across independent processes, synchronized by pipes.

The provider/probe use the existing fleet world. The processes, journal,
flocks and archive pruning are real; no scheduling sleeps establish overlap.
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

from cassini.fleet import archive
from cassini.fleet.journal import JsonlJournal
from tests.fleet_world import IDLE, paid_hour_ending, server

_DRIVER = r"""
import contextlib
import fcntl
import os
import sys
from dataclasses import replace
from pathlib import Path
from typer.testing import CliRunner
from cassini import main
from cassini.fleet import archive, cli, context, reconcile

stage, ready, resume, outer, abort = sys.argv[1:]
ready, resume = int(ready), int(resume)

def pause():
    os.write(ready, b"ready")
    assert os.read(resume, 1) == b"x", "parent did not release checkpoint"
    if abort == "yes":
        raise KeyboardInterrupt

if stage == "listing":
    original = cli._before_the_probe
    def listing(value):
        pause()
        original(value)
    cli._before_the_probe = listing
elif stage == "copy":
    original = reconcile._copy
    def copy(*args, **kwargs):
        pause()
        return original(*args, **kwargs)
    reconcile._copy = copy
elif stage == "prune":
    original_build = context.build
    def build(*args, **kwargs):
        return replace(original_build(*args, **kwargs), archiver=lambda root: archive.RsyncArchiver(Path(root)))
    context.build = build
    original = reconcile._prune
    def prune(value):
        pause()
        return original(value)
    reconcile._prune = prune

# The scheduler holds this external lock before starting Cassini. It must
# not conflict with the internal lock Cassini itself takes.
with contextlib.ExitStack() as stack:
    if outer == "yes":
        path = Path(os.environ["XDG_STATE_HOME"]) / "cassini" / "fleet-reconcile.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = stack.enter_context(path.open("a"))
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    result = CliRunner().invoke(main.app, ["fleet", "reconcile", "--apply", "--json"])
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        sys.stderr.write(repr(result.exception))
    raise SystemExit(result.exit_code)
"""


def _cli(*args, env=None):
    return subprocess.run(
        [sys.executable, "-c", "from cassini.main import app; app()", "fleet", "reconcile", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


@contextlib.contextmanager
def _paused(stage, *, outer=False, abort=False):
    ready_r, ready_w = os.pipe()
    resume_r, resume_w = os.pipe()
    process = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-c",
            _DRIVER,
            stage,
            str(ready_w),
            str(resume_r),
            "yes" if outer else "no",
            "yes" if abort else "no",
        ],
        pass_fds=(ready_w, resume_r),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    os.close(ready_w)
    os.close(resume_r)
    try:
        assert select.select([ready_r], [], [], 30)[0], "reconcile never reached checkpoint"
        assert os.read(ready_r, 5) == b"ready", process.communicate(timeout=10)
        yield process
    finally:
        try:
            if process.poll() is None:
                os.write(resume_w, b"x")
            process.communicate(timeout=30)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=10)
            os.close(ready_r)
            os.close(resume_w)


def _idle_world(world):
    now = datetime.now(timezone.utc)
    return world.make(
        world.pool(idle=30),
        machines={"fleet-burst-1": IDLE},
        servers=[server("101", "burst-1", created=paid_hour_ending(now), busy_at=now - timedelta(hours=2))],
    )


@pytest.mark.parametrize("stage", ["listing", "copy", "prune"])
@pytest.mark.parametrize("outer", [False, True], ids=["manual", "scheduled"])
def test_apply_refuses_another_reconcile_through_its_last_mutation(world, stage, outer):
    _idle_world(world)
    entry = world.tmp / "archive" / "old-999"
    if stage == "prune":
        world.make(world.pool())
        # A legacy entry, read and actually removed by the real archive.
        entry.mkdir(parents=True)
        (entry / archive.MARKER_FILE).write_text(
            json.dumps(
                {
                    "pool": "burst",
                    "copied_at": (datetime.now(timezone.utc) - timedelta(days=90)).isoformat(),
                }
            )
        )

    with _paused(stage, outer=outer) as holder:
        before = world.path.read_bytes()
        journal_before = world.journal_file.read_bytes() if world.journal_file.exists() else None
        # A different configuration file still addresses the SAME journal.
        other_config = world.tmp / "other-fleet.toml"
        other_config.write_bytes(world.config.read_bytes())
        alias = world.tmp / "state-alias"
        alias.symlink_to(world.tmp, target_is_directory=True)
        env = {
            **os.environ,
            "CASSINI_FLEET_CONFIG": str(other_config),
            "CASSINI_FLEET_JOURNAL": str(alias / world.journal_file.name),
        }
        refused = _cli("--apply", "--json", env=env)
        assert refused.returncode == 75, (refused.stdout, refused.stderr)
        assert "another fleet reconcile" in refused.stderr
        [lock] = world.tmp.glob("*.reconcile.lock")
        lock_inode = lock.stat().st_ino
        assert world.path.read_bytes() == before, "contender mutated the provider or copied results"
        assert (world.journal_file.read_bytes() if world.journal_file.exists() else None) == journal_before
        if stage == "copy":
            assert any(line.get("event") == "intent" for line in world.journal())
            assert world.deleted() == []
        if stage == "prune":
            assert entry.is_dir(), "the checkpoint must precede actual pruning"
    assert holder.returncode == 0, holder.communicate()
    assert lock.stat().st_ino == lock_inode, "do not unlink a lock another process may have opened"
    assert world.deleted() == ([] if stage == "prune" else ["101"])
    if stage == "prune":
        assert not entry.exists(), "pruning must finish under the held lock"
    again = _cli("--apply", "--json")
    assert again.returncode == 0, (again.stdout, again.stderr)


def test_dry_run_neither_creates_a_lock_nor_waits_for_an_applier(world):
    _idle_world(world)
    before = world.path.read_bytes()
    unused = world.tmp / "unused-state"
    dry = _cli("--json", env={**os.environ, "CASSINI_FLEET_JOURNAL": str(unused / "journal.jsonl")})
    assert dry.returncode == 0, dry.stderr
    assert world.path.read_bytes() == before
    assert not world.journal_file.exists()
    assert not unused.exists(), "a dry run must not create even the journal/lock directory"
    with _paused("listing"):
        dry = _cli("--json")
        assert dry.returncode == 0, dry.stderr
        assert json.loads(dry.stdout)["applied"] is False
        assert world.path.read_bytes() == before
        assert not world.journal_file.exists()


@pytest.mark.parametrize("end", ["interrupt", "terminate"])
def test_lock_is_released_on_exception_and_process_death(world, end):
    _idle_world(world)
    with _paused("listing", abort=end == "interrupt") as holder:
        if end == "terminate":
            holder.terminate()
            holder.wait(timeout=10)
    assert holder.returncode != 0
    applied = _cli("--apply", "--json")
    assert applied.returncode == 0, (applied.stdout, applied.stderr)
    assert world.deleted() == ["101"]


@pytest.mark.parametrize(
    "failure", ["not-a-directory", "symlink-loop", "alias-cycle", "parent-loop", "missing-prefix-loop"]
)
def test_a_lock_io_failure_is_reported_as_journal_failure_and_never_mutates(world, monkeypatch, failure):
    _idle_world(world)
    blocker = world.tmp / failure
    if failure == "symlink-loop":
        blocker.symlink_to(blocker)
        journal = blocker
    elif failure == "alias-cycle":
        other = world.tmp / "other-alias"
        blocker.symlink_to(other)
        other.symlink_to(blocker)
        journal = blocker
    elif failure == "parent-loop":
        blocker.symlink_to(blocker, target_is_directory=True)
        journal = blocker / "journal.jsonl"
    elif failure == "missing-prefix-loop":
        blocker.symlink_to(blocker)
        journal = world.tmp / "missing" / ".." / blocker.name
    else:
        blocker.write_text("")
        journal = blocker / "journal.jsonl"
    monkeypatch.setenv("CASSINI_FLEET_JOURNAL", str(journal))
    before = world.path.read_bytes()
    failed = _cli("--apply", "--json")
    assert failed.returncode == 1, (failed.stdout, failed.stderr)
    report = json.loads(failed.stdout)
    assert report["journal_errors"]
    assert "lock" in " ".join(report["journal_errors"])
    assert world.path.read_bytes() == before
    assert report["applied"] is False


@pytest.mark.parametrize("shape", ["self-loop", "alias-cycle", "parent-loop", "unsearchable-parent"])
def test_invalid_journal_target_never_yields_or_creates_a_sibling_lock(tmp_path, shape):
    target = tmp_path / "target"
    path = target
    if shape == "alias-cycle":
        other = tmp_path / "other"
        target.symlink_to(other)
        other.symlink_to(target)
    elif shape == "unsearchable-parent":
        target.mkdir()
        path = target / "journal.jsonl"
        path.write_text("")
        target.chmod(0)
    else:
        target.symlink_to(target, target_is_directory=shape == "parent-loop")
        if shape == "parent-loop":
            path = target / "journal.jsonl"
    journal = JsonlJournal(path)
    try:
        if shape == "unsearchable-parent" and os.access(target, os.X_OK):
            pytest.skip("this user can search mode-000 directories")
        with pytest.raises(OSError):
            with journal.reconciling():
                pytest.fail("an invalid target granted reconciliation permission")
        assert journal.path == path
    finally:
        if shape == "unsearchable-parent":
            target.chmod(0o700)
    assert not list(tmp_path.rglob("*.reconcile.lock"))


@pytest.mark.parametrize("prefix", ["missing/..", "missing/nested/../..", "existing/missing/../.."])
@pytest.mark.parametrize("shape", ["self-loop", "alias-cycle", "alias-to-loop"])
def test_missing_prefix_dotdot_cannot_hide_a_cyclic_journal_target(tmp_path, prefix, shape):
    (tmp_path / "existing").mkdir()
    loop = tmp_path / "loop"
    if shape == "alias-cycle":
        other = tmp_path / "other"
        loop.symlink_to(other.name)
        other.symlink_to(loop.name)
    else:
        loop.symlink_to(loop.name)
    configured = tmp_path / prefix / loop.name
    if shape == "alias-to-loop":
        alias = tmp_path / "configured.jsonl"
        alias.symlink_to(configured.relative_to(tmp_path))
        configured = alias
    journal = JsonlJournal(configured)
    with pytest.raises(OSError):
        with journal.reconciling():
            pytest.fail("a missing prefix hid a cyclic target and granted reconciliation permission")
    assert journal.path == configured
    assert not list(tmp_path.rglob("*.reconcile.lock"))


@pytest.mark.parametrize("shape", ["target-prefix-loop", "target-prefix-loop-child", "normalized-away-loop"])
def test_missing_components_inside_symlink_targets_cannot_hide_cycles(tmp_path, shape):
    loop = tmp_path / "loop"
    loop.symlink_to("loop" if shape == "normalized-away-loop" else "missing/../loop")
    configured = loop
    if shape == "target-prefix-loop-child":
        configured = loop / "journal.jsonl"
    elif shape == "normalized-away-loop":
        configured = tmp_path / "missing" / ".." / "loop" / ".." / "journal.jsonl"
    journal = JsonlJournal(configured)
    with pytest.raises(OSError):
        with journal.reconciling():
            pytest.fail("resolution normalized a cyclic symlink out of the journal path")
    assert journal.path == configured
    assert not list(tmp_path.rglob("*.reconcile.lock"))


def test_missing_prefix_does_not_hide_a_nondirectory_before_dotdot(tmp_path):
    (tmp_path / "file").write_text("")
    configured = tmp_path / "missing" / ".." / "file" / ".." / "journal.jsonl"
    with pytest.raises(NotADirectoryError):
        with JsonlJournal(configured).reconciling():
            pytest.fail("a regular file was traversed as a parent directory")
    assert not list(tmp_path.rglob("*.reconcile.lock"))


@pytest.mark.parametrize(
    "shape",
    [
        "direct",
        "dangling-alias",
        "dangling-directory-alias",
        "missing-dotdot",
        "nested-missing-dotdot",
        "dangling-alias-dotdot",
        "dangling-directory-alias-dotdot",
        "existing-alias-dotdot",
        "repeated-alias-dotdot",
    ],
)
def test_first_use_journal_and_dangling_aliases_share_the_canonical_lock(world, shape):
    _idle_world(world)
    target = world.tmp / "new-state" / "nested" / "journal.jsonl"
    configured = target
    if shape.startswith("dangling-alias"):
        intermediate = world.tmp / "intermediate.jsonl"
        prefix = "missing/../" if shape == "dangling-alias-dotdot" else ""
        intermediate.symlink_to(prefix + str(target.relative_to(world.tmp)))
        configured = world.tmp / "configured.jsonl"
        configured.symlink_to(intermediate.name)
    elif shape.startswith("dangling-directory-alias"):
        alias = world.tmp / "state-alias"
        alias.symlink_to(
            "missing/../new-state" if shape == "dangling-directory-alias-dotdot" else "new-state",
            target_is_directory=True,
        )
        configured = alias / "nested" / "journal.jsonl"
    elif shape == "missing-dotdot":
        configured = world.tmp / "missing" / ".." / target.relative_to(world.tmp)
    elif shape == "nested-missing-dotdot":
        configured = world.tmp / "missing" / "child" / ".." / ".." / target.relative_to(world.tmp)
    elif shape in ("existing-alias-dotdot", "repeated-alias-dotdot"):
        (world.tmp / "existing").mkdir()
        alias = world.tmp / "existing-alias"
        alias.symlink_to("existing", target_is_directory=True)
        configured = world.tmp / "missing" / ".." / alias.name / ".."
        if shape == "repeated-alias-dotdot":
            configured = configured / alias.name / ".."
        configured = configured / target.relative_to(world.tmp)

    journal = JsonlJournal(configured)
    lock = target.with_name(target.name + ".reconcile.lock")
    before = world.path.read_bytes()
    with journal.reconciling():
        assert journal.path == target.resolve()
        assert not target.exists(), "taking the lock must not create an empty journal"
        lock_inode = lock.stat().st_ino
        for path in (configured, target):
            refused = _cli("--apply", "--json", env={**os.environ, "CASSINI_FLEET_JOURNAL": str(path)})
            assert refused.returncode == 75, (refused.stdout, refused.stderr)
        assert world.path.read_bytes() == before
    applied = _cli("--apply", "--json", env={**os.environ, "CASSINI_FLEET_JOURNAL": str(configured)})
    assert applied.returncode == 0, (applied.stdout, applied.stderr)
    assert world.deleted() == ["101"]
    assert target.is_file()
    assert lock.stat().st_ino == lock_inode
    if shape.startswith("dangling-alias"):
        assert configured.is_symlink() and intermediate.is_symlink()
    elif shape.startswith("dangling-directory-alias"):
        assert alias.is_symlink()


def test_independent_journals_do_not_contend(world):
    world.make()
    with _paused("listing"):
        separate = _cli(
            "--apply", "--json", env={**os.environ, "CASSINI_FLEET_JOURNAL": str(world.tmp / "separate.jsonl")}
        )
        assert separate.returncode == 0, (separate.stdout, separate.stderr)


@pytest.mark.parametrize("symlink", [False, True], ids=["direct", "journal-symlink"])
def test_journal_rotation_does_not_replace_the_reconcile_lock(world, symlink):
    world.make()
    journal = JsonlJournal(world.journal_file)
    ancient = datetime.now(timezone.utc) - timedelta(days=40)
    target = world.tmp / "target.jsonl" if symlink else world.journal_file
    target.write_text(json.dumps({"at": ancient.isoformat(), "event": "old"}) + "\n")
    if symlink:
        world.journal_file.symlink_to(target)
    original_inode = target.stat().st_ino
    with journal.reconciling():
        assert journal.rotate(lambda lines: ()) is None
        assert target.stat().st_ino != original_inode
        assert world.journal_file.is_symlink() is symlink
        refused = _cli("--apply", "--json")
        assert refused.returncode == 75, (refused.stdout, refused.stderr)
    again = _cli("--apply", "--json")
    assert again.returncode == 0, (again.stdout, again.stderr)
