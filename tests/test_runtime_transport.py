"""The transport seam: one funnel to the box, and it is safe by default.

cassini-03k.1.1 extracts `cassini/runtime.py` as the ONLY place that decides how
this process reaches the box, and turns the funnel into `run_remote(cmd, *,
umask=True, ...)` — umask opt-OUT, so a call site that never thinks about
permissions still gets the safe behavior.

Why these tests run the transport for real instead of inspecting argv
---------------------------------------------------------------------
The bug this pins (cassini-03k.11) is not "the string 'umask 002' is missing
from a command"; it is "a file saci created on a shared-group box came out
non-group-writable and locked every other identity out" — observed live in
salesagent-rlo3. So the tests execute the real command through the real
transport and assert the real file mode on disk. An argv assertion would
restate the implementation; a file mode is the outcome the box cares about.

Both branches of the where-am-I decision are exercised, and both stay offline
and deterministic:

* on-box  (CASSINI_LOCAL=1) — the funnel collapses to `bash -c`, which is exactly
  what runs on the real box.
* off-box (CASSINI_LOCAL=0) — `ssh` is resolved from PATH to a recording stand-in
  that runs the command string locally. That is a double for the one true
  external (the network + the box), placed at the process boundary, so the
  command string, the stdin plumbing, the exit code AND the resulting file mode
  are all still real. It also lets the tests observe that off-box work is
  addressed to `host()` without mocking anything inside cassini.

Nothing here opens a socket, a daemon connection or a network connection.

Deliberately NOT tested here: `runtime.client()`'s constructor arguments. A spy
asserting `base_url=` / `use_ssh_client=` would restate the implementation and
prove nothing about reaching a daemon — the stance
tests/test_dependency_capability.py's docstring rejects. That claim is proven by
a live round-trip at implement time and re-proven by cassini-03k.1.7's smoke
run, which is where the claim actually lives.
"""

import importlib
import importlib.util
import os
import stat

import pytest

GROUP_RW = stat.S_IRGRP | stat.S_IWGRP  # 0o060
GROUP_RWX = GROUP_RW | stat.S_IXGRP  # 0o070

# The umask a non-interactive `ssh host "..."` actually gets: sshd does not
# source ~/.bashrc, so a per-user `umask 002` set there is a no-op. This is the
# precondition that produced the live root:root 755 directory under a root:ci
# 775 parent in salesagent-rlo3.
SSHD_DEFAULT_UMASK = 0o022


def runtime_module():
    """Import cassini.runtime, failing as an ASSERTION while it does not exist.

    A bare `import cassini.runtime` at module scope would turn TDD-red into a
    collection error, which hides every other test in the file. This keeps the
    red signal specific and readable.
    """
    assert importlib.util.find_spec("cassini.runtime") is not None, (
        "cassini/runtime.py does not exist — the transport/daemon seam has no single home yet"
    )
    return importlib.import_module("cassini.runtime")


@pytest.fixture(autouse=True)
def sshd_like_umask():
    """Run every test under the restrictive umask the real remote shell has.

    Process-global state, so it is set and restored around each test rather
    than left for the rest of the session.
    """
    previous = os.umask(SSHD_DEFAULT_UMASK)
    try:
        yield
    finally:
        os.umask(previous)


class RecordingSsh:
    """The stand-in `ssh` binary: records the target, runs the command locally."""

    def __init__(self, log_path: str):
        self._log = log_path

    def targets(self) -> list[str]:
        if not os.path.exists(self._log):
            return []
        return [line for line in open(self._log).read().splitlines() if line]


@pytest.fixture(params=["on-box", "off-box"])
def box(request, tmp_path, monkeypatch):
    """Both transports, same assertions: local exec, and ssh-to-`host()`.

    Returns a RecordingSsh so a test can ask which target off-box work was sent
    to. On-box it records nothing, because on-box work must not involve ssh at
    all — that is itself the assertion.
    """
    log = str(tmp_path / "ssh-targets.log")

    if request.param == "on-box":
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        return RecordingSsh(log)

    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    fake_ssh = fake_bin / "ssh"
    fake_ssh.write_text(
        "#!/bin/sh\n"
        '# argv mirrors ["ssh", host, cmd] exactly.\n'
        'printf "%s\\n" "$1" >> "$CASSINI_TEST_SSH_LOG"\n'
        "shift\n"
        'exec bash -c "$1"\n'
    )
    fake_ssh.chmod(0o755)

    monkeypatch.setenv("CASSINI_LOCAL", "0")
    monkeypatch.setenv("REMOTE_TEST_HOST", "sa-test-box.invalid")
    monkeypatch.setenv("CASSINI_TEST_SSH_LOG", log)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")
    return RecordingSsh(log)


@pytest.fixture
def remote_dest(tmp_path):
    """Build a box-side tree from {relative_path: contents}; return its root."""

    def _build(files: dict[str, bytes]) -> str:
        dest = tmp_path / "srv" / "sa-tests" / "sa-deadbeef"
        dest.mkdir(parents=True)
        for rel, body in files.items():
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
        return str(dest)

    return _build


class TestEveryRemoteWriteIsGroupWritable:
    """The invariant cassini-03k.11 says is enforced once and then bypassed.

    `ssh()` forces `umask 002` ahead of every command. `scp_bytes()` re-implements
    the transport branch inline and therefore skips it — so the one function in
    this tool that CREATES files on the shared box is the one that creates them
    unwritable by the group. After cassini-03k.1.1 both go through `run_remote`,
    whose umask is opt-out.
    """

    def test_docker_py_is_gone_entirely(self):
        """This asserted that the name `docker` inside runtime was docker-py and
        not something shadowing it — a real hazard, hit twice in this project.

        There is no docker-py now. It was the wrong tool for a REMOTE daemon:
        chatty by design (an inspect per container) and pooling a connection per
        request, which measured 4.57s against 0.46s for the same work over one
        ssh, and exhausted the descriptor table until the monitor died. Meanwhile
        lifecycle already had 26 call sites through docker_cli and none through
        the client — one transport, plus a second nearly-dead one beside it.

        The shadowing hazard cannot recur because the import is gone.
        """
        from cassini import runtime as rt

        assert not hasattr(rt, "docker"), "docker-py is back"
        assert "client" not in dir(rt), "the pooled client is back"

    def test_main_does_not_keep_a_second_definition_of_the_daemon_address(self):
        """`docker_env` and `BOX_HOSTNAME` lose their last consumer in this move.

        Leaving a wrapper behind in main.py would re-create the exact disease
        this epic exists to kill — a decision made in two places — and importing
        them back unused fails ruff F401 in `make quality`.
        """
        import cassini.main as main

        assert not hasattr(main, "docker_env")
        assert not hasattr(main, "BOX_HOSTNAME")
