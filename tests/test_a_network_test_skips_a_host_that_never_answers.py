"""A network-marked test whose host never answers is skipped, naming the
host, within a bound: never a hang (cassini-2i57.21).

`network` is the one marker that lets a fast-batch test make a real ssh
(tests/conftest.py). With worker-vm hanging ssh machine-wide (its alias goes
through a ProxyJump and a ControlMaster), the network-marked rsync test in
tests/test_file_consumers.py stalled a `make quality-fast` run for 10.5
minutes: its first ssh, the socket probe in identity._resolve_docker_socket(),
carries neither a ConnectTimeout nor a timeout.

Each test below runs that rsync test, unchanged, in a child pytest session
with REMOTE_TEST_HOST naming `blackholed-host`, an alias in this test's own ssh
config, behind which the host is dark in one of two ways:

- "never answers": a local listener that accepts the connection and says
  nothing, as a host behind a hung jump or a wedged master does;
- "drops packets": 192.0.2.1, TEST-NET-1 (RFC 5737), which no host answers.

ssh reads ~/.ssh/config from the password database, not from $HOME, so the
alias is defined by an `ssh` first on the child's PATH that runs the real one
with `-F`. Every ssh the child makes finds it there, cassini's own and the
docker CLI's. Nothing reaches a real host: both shapes are dark by
construction, and `-F` keeps the owner's ssh configuration out.
"""

from __future__ import annotations

import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ALIAS = "blackholed-host"
NETWORK_TEST = "test_rsync_goes_to_the_vm_from_the_physical_host"
NETWORK_TEST_ID = f"tests/test_file_consumers.py::TestSyncTargetsTheWorkloadHost::{NETWORK_TEST}"
# How long the network test itself may take against a dark host. Its bound is
# a few seconds of ConnectTimeout; this leaves room for a loaded machine.
BOUND_S = 30
# The whole child session, start-up and collection included. Past this the
# test is hanging, and the child and every ssh under it are killed.
CHILD_TIMEOUT_S = 120


@pytest.fixture
def silent_host() -> Iterator[int]:
    """A port on 127.0.0.1 that accepts every connection and never sends a
    byte, not even the ssh banner. Connections are held open until the test
    ends."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    held: list[socket.socket] = []

    def accept() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            held.append(conn)

    threading.Thread(target=accept, daemon=True).start()
    try:
        yield listener.getsockname()[1]
    finally:
        listener.close()
        for conn in held:
            conn.close()


def _alias(tmp_path: Path, hostname: str, port: int) -> Path:
    """A bin directory holding an `ssh` that knows ALIAS as `hostname:port`."""
    config = tmp_path / "ssh_config"
    config.write_text(f"Host {ALIAS}\n  HostName {hostname}\n  Port {port}\n  ControlMaster no\n")
    real_ssh = shutil.which("ssh")
    assert real_ssh, "no ssh client on PATH: the network test it drives needs one too"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "ssh"
    shim.write_text(f'#!/bin/sh\nexec {shlex.quote(real_ssh)} -F {shlex.quote(str(config))} "$@"\n')
    shim.chmod(0o755)
    return bin_dir


def _child_env(bin_dir: Path) -> dict[str, str]:
    """The child's environment, built rather than inherited wholesale: a
    DOCKER_HOST of unix:// would answer the socket probe without any ssh, and
    the parent's xdist and addopts settings are not the child's."""
    dropped = {"DOCKER_HOST", "CASSINI_LOCAL", "PYTEST_ADDOPTS"}
    env = {k: v for k, v in os.environ.items() if k not in dropped and not k.startswith("PYTEST_XDIST")}
    env["REMOTE_TEST_HOST"] = ALIAS
    env["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
    env["PYTHONPATH"] = str(ROOT)
    return env


def _run_against_dark_host(tmp_path: Path, bin_dir: Path, shape: str) -> ET.Element:
    """The network test's <testcase> from a child session aimed at ALIAS."""
    report = tmp_path / "report.xml"
    child = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:xdist",
            f"--junitxml={report}",
            NETWORK_TEST_ID,
        ],
        cwd=ROOT,
        env=_child_env(bin_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        out, _ = child.communicate(timeout=CHILD_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        out, _ = child.communicate()
        pytest.fail(
            f"the network test against a host that {shape} was still running after {CHILD_TIMEOUT_S}s "
            f"and was killed: it hangs instead of skipping.\n{out}"
        )
    assert report.exists(), out
    [case] = [c for c in ET.parse(report).getroot().iter("testcase") if c.get("name") == NETWORK_TEST]
    case.set("child-exit", str(child.returncode))
    case.set("child-output", out)
    return case


@pytest.mark.parametrize("shape", ["never answers", "drops packets"])
def test_a_network_test_against_a_dark_host_skips_naming_it_within_its_bound(tmp_path, silent_host, shape):
    hostname, port = ("127.0.0.1", silent_host) if shape == "never answers" else ("192.0.2.1", 22)
    bin_dir = _alias(tmp_path, hostname, port)

    case = _run_against_dark_host(tmp_path, bin_dir, shape)

    out = case.get("child-output")
    failed = [child for child in case if child.tag in ("failure", "error")]
    assert not failed, f"the network test failed against a host that {shape}, instead of skipping:\n{out}"
    skipped = case.find("skipped")
    assert skipped is not None, f"the network test was not skipped against a host that {shape}:\n{out}"
    reason = skipped.get("message") or ""
    assert ALIAS in reason, f"the skip does not name the host: {reason!r}"
    assert "ssh" in reason, f"the skip does not say what did not answer: {reason!r}"
    assert float(case.get("time") or "inf") < BOUND_S, (
        f"the network test took {case.get('time')}s against a host that {shape}; its bound is {BOUND_S}s"
    )
    assert case.get("child-exit") == "0", out
