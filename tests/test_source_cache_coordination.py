"""Cross-process source-cache transactions and safe Git operation diagnostics.

Every Git operation uses a temporary local origin. The held command in the
child is instrumentation before a real Git execution, not a fake Git reply.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cassini import repo, srccache
from tests.conftest import scrubbed_git_env
from tests.test_srccache import _bare_origin, _push_update

_CHILD = r"""
import json
from pathlib import Path
import subprocess
import sys
import time
sys.path.insert(0, sys.argv[1])
from cassini import repo, srccache
config = json.loads(sys.argv[2])
root = Path(config['signals'])
run = subprocess.run

def observed_run(argv, *args, **kwargs):
    if argv and argv[0] == 'git':
        with (root / 'operations').open('a') as output:
            output.write(json.dumps(argv) + '\n')
        if config['hold'] and not (root / 'entered').exists():
            (root / 'entered').touch()
            deadline = time.monotonic() + 15
            while not Path(config['release']).exists():
                if time.monotonic() >= deadline:
                    raise RuntimeError('test did not release its held command')
                time.sleep(.01)
    return run(argv, *args, **kwargs)

repo.subprocess.run = observed_run
(root / 'requested').touch()
try:
    srccache.resolved_source_root(cache_dir=config['cache'], remote_url=config['origin'], allow_stale=False)
    (root / 'success').touch()
except Exception as failure:
    (root / 'failure').write_text(type(failure).__name__ + ': ' + str(failure))
    raise
"""


def _wait_for(path: Path, child: subprocess.Popen, *, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if child.poll() is not None:
            stdout, stderr = child.communicate()
            pytest.fail(f"cache child exited before {path.name}: {stdout!r} {stderr!r}")
        if time.monotonic() >= deadline:
            pytest.fail(f"cache child did not reach {path.name}")
        time.sleep(0.01)


def _start_child(cache: Path, origin: Path, signals: Path, release: Path, *, hold: bool) -> subprocess.Popen:
    signals.mkdir()
    config = {
        "cache": str(cache),
        "origin": str(origin),
        "signals": str(signals),
        "release": str(release),
        "hold": hold,
    }
    return subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(Path(repo.__file__).resolve().parent.parent), json.dumps(config)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=scrubbed_git_env(),
    )


def _finish(child: subprocess.Popen) -> None:
    try:
        stdout, stderr = child.communicate(timeout=20)
    except BaseException:
        # This handle owns an unreaped test child, never a production process.
        child.kill()
        child.communicate()
        raise
    assert child.returncode == 0, (stdout, stderr)


def _finish_all(children: list[subprocess.Popen]) -> None:
    first_failure = sys.exception()
    for child in children:
        try:
            _finish(child)
        except BaseException as failure:
            if first_failure is None:
                first_failure = failure
    if first_failure is not None:
        raise first_failure


@pytest.mark.serial
@pytest.mark.parametrize("existing", [False, True], ids=["initial-clone", "refresh"])
@pytest.mark.parametrize("alias", [False, True], ids=["same-path", "symlink-parent"])
def test_two_processes_serialize_the_whole_real_git_transaction(tmp_path, existing, alias):
    origin, work = _bare_origin(tmp_path, files={"marker.txt": "v1\n"})
    parent = tmp_path / "real"
    parent.mkdir()
    cache = parent / "cache"
    if existing:
        srccache.resolved_source_root(cache_dir=str(cache), remote_url=str(origin))
        _push_update(work, {"marker.txt": "v2\n"})
    second_cache = cache
    if alias:
        linked = tmp_path / "alias"
        linked.symlink_to(parent, target_is_directory=True)
        second_cache = linked / "cache"
    release = tmp_path / "release"
    first_signals, second_signals = tmp_path / "first", tmp_path / "second"
    children = []
    try:
        first = _start_child(cache, origin, first_signals, release, hold=True)
        children.append(first)
        _wait_for(first_signals / "entered", first)
        second = _start_child(second_cache, origin, second_signals, release, hold=False)
        children.append(second)
        _wait_for(second_signals / "requested", second)
        # The second interpreter is alive and has requested the same cache.
        # It must not execute even its first Git command while the first
        # transaction owns it, including through a different path spelling.
        deadline = time.monotonic() + 0.35
        while time.monotonic() < deadline:
            assert not (second_signals / "operations").exists()
            assert second.poll() is None
            time.sleep(0.01)
    finally:
        release.touch()
        _finish_all(children)
    assert (cache / "marker.txt").read_text() == ("v2\n" if existing else "v1\n")
    operations = [json.loads(line) for line in (second_signals / "operations").read_text().splitlines()]
    assert [operation[3] for operation in operations] == ["fetch", "reset", "clean"]
    assert (second_signals / "success").exists()
    assert not (cache / ".git" / "index.lock").exists()


@pytest.mark.serial
def test_a_blocked_cache_does_not_hold_other_caches_or_run_capacity(tmp_path):
    origin, _ = _bare_origin(tmp_path, files={"marker.txt": "v1\n"})
    release = tmp_path / "release"
    first_signals, second_signals = tmp_path / "first", tmp_path / "second"
    children = []
    try:
        first = _start_child(tmp_path / "cache-a", origin, first_signals, release, hold=True)
        children.append(first)
        _wait_for(first_signals / "entered", first)
        second = _start_child(tmp_path / "cache-b", origin, second_signals, release, hold=False)
        children.append(second)
        _wait_for(second_signals / "success", second)
        assert not release.exists()
        assert (tmp_path / "cache-b" / "marker.txt").read_text() == "v1\n"
    finally:
        release.touch()
        _finish_all(children)


@pytest.mark.serial
def test_lock_wait_is_bounded_and_does_not_remove_another_owners_lock(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    lock = Path(str(cache.resolve()) + ".lock")
    monkeypatch.setattr(repo, "_SOURCE_LOCK_TIMEOUT_S", 0.05)
    with lock.open("w") as held:
        held.write("test owner\n")
        held.flush()
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        started = time.monotonic()
        with pytest.raises(repo.SourceMirrorFailed) as raised:
            repo.sync_mirror(str(cache), str(tmp_path / "absent.git"))
        elapsed = time.monotonic() - started
        assert raised.value.operation == "lock"
        assert raised.value.category == "lock-timeout"
        assert raised.value.returncode is None
        assert 0.04 <= elapsed < 2
        assert lock.read_text() == "test owner\n"
        assert not cache.exists()


@pytest.mark.parametrize("operation", ["clone", "fetch", "reset"])
def test_real_git_failures_retain_only_safe_operation_and_exit_status(tmp_path, capsys, operation):
    secret = "DO-NOT-PRINT-test-credential"
    origin, work = _bare_origin(tmp_path, name=secret, files={"marker.txt": "v1\n"})
    cache = tmp_path / "cache"
    if operation != "clone":
        srccache.resolved_source_root(cache_dir=str(cache), remote_url=str(origin))
    if operation == "reset":
        _push_update(work, {"marker.txt": "v2\n"})
        (cache / ".git" / "index.lock").write_text(secret)
    else:
        shutil.rmtree(origin)
    with pytest.raises(repo.SourceMirrorFailed) as raised:
        repo.sync_mirror(str(cache), str(origin))
    failure = raised.value
    assert failure.operation == operation
    assert failure.category == "git-exit"
    assert failure.returncode == 128
    assert secret not in str(failure)
    with pytest.raises(srccache.SourceCacheUnavailable) as policy_failure:
        srccache.resolved_source_root(cache_dir=str(cache), remote_url=str(origin), allow_stale=False)
    diagnostic = str(policy_failure.value) + capsys.readouterr().err
    assert operation in diagnostic
    assert "128" in diagnostic
    assert secret not in diagnostic
    if operation == "reset":
        assert (cache / "marker.txt").read_text() == "v1\n"
        assert (cache / ".git" / "index.lock").read_text() == secret


@pytest.mark.parametrize("operation", ["clone", "fetch", "reset", "clean"])
def test_failure_diagnostics_never_echo_git_argv_or_stderr(tmp_path, monkeypatch, capsys, operation):
    origin, _ = _bare_origin(tmp_path, files={"marker.txt": "v1\n"})
    cache = tmp_path / "cache"
    if operation != "clone":
        srccache.resolved_source_root(cache_dir=str(cache), remote_url=str(origin))
    real_run = repo.subprocess.run
    secret = "https://private-user:DO-NOT-PRINT-token@example.invalid/repository.git"

    def fail_one(argv, *args, **kwargs):
        actual_operation = argv[1] if argv[1] == "clone" else argv[3]
        if actual_operation == operation:
            raise subprocess.CalledProcessError(73, [*argv, secret], output=secret, stderr=secret)
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(repo.subprocess, "run", fail_one)
    with pytest.raises(srccache.SourceCacheUnavailable) as raised:
        srccache.resolved_source_root(cache_dir=str(cache), remote_url=secret, allow_stale=False)
    diagnostic = str(raised.value) + capsys.readouterr().err
    assert operation in diagnostic
    assert "73" in diagnostic
    for sensitive in [secret, "private-user", "DO-NOT-PRINT-token", "example.invalid"]:
        assert sensitive not in diagnostic


def test_inherited_git_location_cannot_reset_an_unrelated_checkout(tmp_path, monkeypatch):
    origin, work = _bare_origin(tmp_path, files={"marker.txt": "v1\n"})
    cache = tmp_path / "cache"
    srccache.resolved_source_root(cache_dir=str(cache), remote_url=str(origin))
    _, victim = _bare_origin(tmp_path, name="victim", files={"keep.txt": "owned by user\n"})
    (victim / "keep.txt").write_text("user's uncommitted changes\n")
    (victim / "untracked.txt").write_text("do not clean\n")
    victim_index = (victim / ".git" / "index").read_bytes()
    _push_update(work, {"marker.txt": "v2\n"})
    monkeypatch.setenv("GIT_DIR", str(victim / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(victim))
    monkeypatch.setenv("GIT_INDEX_FILE", str(victim / ".git" / "index"))
    srccache.resolved_source_root(cache_dir=str(cache), remote_url=str(origin), allow_stale=False)
    assert (cache / "marker.txt").read_text() == "v2\n"
    assert (victim / "keep.txt").read_text() == "user's uncommitted changes\n"
    assert (victim / "untracked.txt").read_text() == "do not clean\n"
    assert (victim / ".git" / "index").read_bytes() == victim_index


@pytest.mark.parametrize(
    ("error", "category"),
    [
        (subprocess.TimeoutExpired(["git", "DO-NOT-PRINT-token"], 600, output="DO-NOT-PRINT-token"), "timeout"),
        (FileNotFoundError("DO-NOT-PRINT-token"), "git-unavailable"),
        (PermissionError("DO-NOT-PRINT-token"), "permission-denied"),
        (OSError("DO-NOT-PRINT-token"), "io-error"),
    ],
)
def test_command_creation_failures_are_safe_and_bounded(tmp_path, monkeypatch, capsys, error, category):
    origin, _ = _bare_origin(tmp_path, files={"marker.txt": "v1\n"})
    cache = tmp_path / "cache"

    def fail_command(argv, *args, **kwargs):
        assert kwargs["timeout"] == repo._SOURCE_GIT_TIMEOUT_S
        assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
        raise error

    monkeypatch.setattr(repo.subprocess, "run", fail_command)
    with pytest.raises(srccache.SourceCacheUnavailable) as raised:
        srccache.resolved_source_root(cache_dir=str(cache), remote_url=str(origin), allow_stale=False)
    diagnostic = str(raised.value) + capsys.readouterr().err
    assert "clone" in diagnostic
    assert category in diagnostic
    assert "DO-NOT-PRINT-token" not in diagnostic


@pytest.mark.serial
def test_cleanup_reaps_all_owned_children_and_preserves_the_first_failure(monkeypatch):
    first = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=scrubbed_git_env(),
    )
    second = subprocess.Popen(
        [sys.executable, "-c", "raise SystemExit(7)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=scrubbed_git_env(),
    )
    first_failure = RuntimeError("forced first child communication failure")
    real_communicate = first.communicate

    def fail_once(*args, **kwargs):
        monkeypatch.setattr(first, "communicate", real_communicate)
        raise first_failure

    monkeypatch.setattr(first, "communicate", fail_once)
    try:
        with pytest.raises(RuntimeError) as caught:
            _finish_all([first, second])
        assert caught.value is first_failure
        assert first.returncode is not None
        assert second.returncode == 7
        for child in (first, second):
            with pytest.raises(ChildProcessError):
                os.waitpid(child.pid, os.WNOHANG)
    finally:
        for child in (first, second):
            if child.poll() is None:
                child.kill()
            child.communicate()
