"""Native cleanup keeps the child identity until its last destructive signal."""

import errno
import os
import signal
import subprocess
import sys

import pytest

from cassini import daemon

pytestmark = pytest.mark.serial


@pytest.mark.parametrize("stream", [False, True])
def test_child_is_not_reaped_before_its_group_is_signalled(monkeypatch, stream):
    parents = []
    real_popen = subprocess.Popen
    real_killpg = os.killpg

    def started(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        parents.append(child)
        return child

    def checked(pgid, sig):
        if sig == signal.SIGKILL:
            assert parents[-1].returncode is None, "reaping allowed the owned group ID to be reused"
        return real_killpg(pgid, sig)

    monkeypatch.setattr(daemon.subprocess, "Popen", started)
    monkeypatch.setattr(daemon.os, "killpg", checked)
    command = [sys.executable, "-c", "pass"]
    if stream:
        command = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'HTTP/1.0 200 OK\\r\\n\\r\\n')"]
        result = daemon._stream_logs(command, dict(os.environ), daemon.LogCursor(), 5)
    else:
        result = daemon._capture_build(command, dict(os.environ), 5)
    assert result.returncode == 0


@pytest.mark.parametrize("code", [0, 3])
def test_empty_group_permission_error_needs_post_reap_absence(monkeypatch, code):
    real_killpg = os.killpg
    signals = []

    def empty_group(pgid, sig):
        signals.append(sig)
        if sig == signal.SIGKILL:
            raise PermissionError(errno.EPERM, "native zombie-only group")
        return real_killpg(pgid, sig)

    monkeypatch.setattr(daemon.os, "killpg", empty_group)
    result = daemon._capture_build([sys.executable, "-c", f"raise SystemExit({code})"], dict(os.environ), 5)
    assert result.returncode == code
    assert signals == [signal.SIGKILL, 0]


def test_cleanup_failure_for_a_group_still_present_is_not_hidden(tmp_path, monkeypatch):
    import json
    import time

    from tests.test_build_process_lifetime import _assert_helper_stopped

    record = tmp_path / "helper.json"
    helper = """
import os, sys, time
from pathlib import Path
root = Path(sys.argv[1])
(root / 'helper.pid').write_text(str(os.getpid()))
deadline = time.monotonic() + 60
while not (root / 'stop').exists() and time.monotonic() < deadline:
    time.sleep(.01)
(root / 'stopped').touch()
"""
    command = (
        "import subprocess,sys,json,os; "
        f"child=subprocess.Popen([sys.executable,'-c',{helper!r},sys.argv[2]]); "
        "open(sys.argv[1],'w').write(json.dumps({'pid':child.pid,'group':os.getpgrp()}))"
    )
    real_killpg = os.killpg
    signals = []

    def denied(pgid, sig):
        signals.append(sig)
        if sig == signal.SIGKILL:
            raise PermissionError(errno.EPERM, "cleanup was denied")
        return real_killpg(pgid, sig)

    monkeypatch.setattr(daemon.os, "killpg", denied)
    try:
        with pytest.raises(PermissionError, match="cleanup was denied"):
            daemon._capture_build([sys.executable, "-c", command, str(record), str(tmp_path)], dict(os.environ), 5)
        assert signals == [signal.SIGKILL, 0]
        actual = json.loads(record.read_text())
        assert os.getpgid(actual["pid"]) == actual["group"]
    finally:
        # The leader has already been reaped. Ask our uniquely named helper
        # to stop; never signal a numeric group which could now be reused.
        (tmp_path / "stop").touch()
        deadline = time.monotonic() + 5
        while not (tmp_path / "stopped").exists():
            assert time.monotonic() < deadline, "the owned helper did not acknowledge stopping"
            time.sleep(0.01)
        _assert_helper_stopped(tmp_path)


def test_automatic_child_reaping_refuses_before_creating_a_group(monkeypatch):
    monkeypatch.setattr(daemon.signal, "getsignal", lambda sig: signal.SIG_IGN)

    def forbidden(*args, **kwargs):
        pytest.fail("a group was created without stable child ownership")

    monkeypatch.setattr(daemon.subprocess, "Popen", forbidden)
    with pytest.raises(RuntimeError, match="SIGCHLD"):
        daemon._capture_build([sys.executable, "-c", "pass"], dict(os.environ), 5)
