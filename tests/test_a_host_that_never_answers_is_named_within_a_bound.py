"""A cassini command aimed at a host that does not answer ends within a bound,
naming the host, instead of hanging (cassini-074f).

run_remote() gave ssh no ConnectTimeout, and the docker socket probe in
identity._resolve_docker_socket(), the first ssh of every command that touches
the daemon, had no timeout at all. With the owner's ControlMaster and ProxyJump
setup, a cassini command then hung on a hung box instead of saying the box did
not answer (found by cassini-2i57.21).

Each test runs cassini in a child process with REMOTE_TEST_HOST naming an alias
in the test's own ssh config, the shape
tests/test_a_network_test_skips_a_host_that_never_answers.py uses: ssh reads
~/.ssh/config from the password database, not from $HOME, so the alias is
defined by an `ssh` first on the child's PATH that runs the real one with `-F`.
That `ssh` also records each argv it is handed. Behind the alias the host is
dark in one of three ways:

- "never answers": a local listener that accepts the connection and says
  nothing, as a host behind a hung jump does;
- "drops packets": 192.0.2.1, TEST-NET-1 (RFC 5737), which no host answers;
- "answers, then hangs": a local sshd whose every session runs `sleep`
  (ForceCommand), as a box whose sshd answers but whose session never starts
  its command does. ConnectTimeout does not end this one; only an overall
  timeout does.

Two more use the local sshd: the socket probe through a ControlMaster that is
already up, with no key the alias could log in with, to show that BatchMode
rides an existing master; and a command that runs past the connect bound and
still finishes, because only the connect is bounded for a command that has no
overall timeout of its own. Nothing reaches a real host: the first two shapes
are dark by construction, the sshd listens on 127.0.0.1, and `-F` keeps the
owner's ssh configuration out.
"""

from __future__ import annotations

import getpass
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from cassini.runtime import SSH_CONNECT_TIMEOUT_S

ROOT = Path(__file__).resolve().parents[1]
ALIAS = "blackholed-host"
# The whole of `cassini containers` against a dark host: the socket probe, the
# handshake's two transports and the diagnostic topology after the refusal,
# each bounded. Past it the command is hanging.
COMMAND_BOUND_S = 60
# The socket probe alone, Python's start-up included.
PROBE_BOUND_S = 30
# Past this the child is killed, with every ssh under it.
CHILD_TIMEOUT_S = 120
# What docker_socket() answers when the probe could not be taken
# (identity.docker_socket(): it never raises).
DEGRADED_SOCKET = "/var/run/docker.sock"
DARK_SHAPES = ["never answers", "drops packets"]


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


@pytest.fixture
def short_dir() -> Iterator[Path]:
    """A directory with a short path: a unix socket path (a ControlPath, the
    box's docker.sock) must fit in 104 bytes, and pytest's tmp_path does not."""
    path = Path(tempfile.mkdtemp(prefix="c074f-", dir="/tmp"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@dataclass(frozen=True)
class Sshd:
    port: int
    client_key: Path
    known_hosts: Path
    xdg_runtime_dir: Path


def _start_sshd(base: Path, *, force_command: str | None = None) -> tuple[Sshd, subprocess.Popen]:
    """An unprivileged sshd on 127.0.0.1 that lets this user in with a key of
    its own. Every session gets XDG_RUNTIME_DIR, which the socket probe reads,
    and runs `force_command` instead of the one asked for when one is given."""
    sshd_bin = shutil.which("sshd", path=f"/usr/sbin:/usr/local/sbin:{os.environ['PATH']}")
    assert sshd_bin, "no sshd on this machine: the 'answers, then hangs' shape and the master test need one"
    for name in ("host_key", "client_key"):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(base / name)], check=True)
    authorized = base / "authorized_keys"
    authorized.write_text((base / "client_key.pub").read_text())
    authorized.chmod(0o600)
    # sshd refuses port 0, so the kernel picks a free port for a moment first.
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    xdg = base / "xdg"
    xdg.mkdir()
    lines = [
        f"Port {port}",
        "ListenAddress 127.0.0.1",
        f"HostKey {base / 'host_key'}",
        f"PidFile {base / 'sshd.pid'}",
        f"AuthorizedKeysFile {authorized}",
        "UsePAM no",
        "StrictModes no",
        "PasswordAuthentication no",
        "KbdInteractiveAuthentication no",
        f"SetEnv XDG_RUNTIME_DIR={xdg}",
    ]
    if force_command:
        lines.append(f"ForceCommand {force_command}")
    config = base / "sshd_config"
    config.write_text("\n".join(lines) + "\n")
    known_hosts = base / "known_hosts"
    known_hosts.write_text(f"[127.0.0.1]:{port} {(base / 'host_key.pub').read_text()}")
    server = subprocess.Popen(
        [sshd_bin, "-D", "-e", "-f", str(config)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if server.poll() is not None:
            pytest.fail(f"sshd exited {server.returncode} before listening:\n{server.stderr.read()}")
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        os.killpg(server.pid, signal.SIGKILL)
        pytest.fail("sshd did not listen within 15s")
    return Sshd(port, base / "client_key", known_hosts, xdg), server


def _stop(server: subprocess.Popen) -> None:
    try:
        os.killpg(server.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    server.wait()


def _alias(base: Path, alias: str, body: str) -> tuple[Path, Path, Path]:
    """A bin directory holding an `ssh` that knows `alias` from `body`, and
    records each argv it is handed. Returns the bin directory, the config and
    the record."""
    config = base / "ssh_config"
    config.write_text(f"Host {alias}\n{body}")
    record = base / "ssh_argv"
    real_ssh = shutil.which("ssh")
    assert real_ssh, "no ssh client on PATH"
    bin_dir = base / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "ssh"
    shim.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\037' \"$@\" >> {shlex.quote(str(record))}\n"
        f"printf '\\036' >> {shlex.quote(str(record))}\n"
        f'exec {shlex.quote(real_ssh)} -F {shlex.quote(str(config))} "$@"\n'
    )
    shim.chmod(0o755)
    return bin_dir, config, record


def _dark_alias(base: Path, shape: str, silent_port: int) -> Path:
    hostname, port = ("127.0.0.1", silent_port) if shape == "never answers" else ("192.0.2.1", 22)
    bin_dir, _, _ = _alias(base, ALIAS, f"  HostName {hostname}\n  Port {port}\n  ControlMaster no\n")
    return bin_dir


def _key_alias_body(sshd: Sshd, identity: Path, extra: str = "") -> str:
    return (
        "  HostName 127.0.0.1\n"
        f"  Port {sshd.port}\n"
        f"  User {getpass.getuser()}\n"
        f"  IdentityFile {identity}\n"
        "  IdentitiesOnly yes\n"
        f"  UserKnownHostsFile {sshd.known_hosts}\n"
        "  StrictHostKeyChecking yes\n"
        f"{extra}"
    )


def _ssh_calls(record: Path) -> list[list[str]]:
    """Each argv the alias's `ssh` was handed, cassini's own only: the docker
    CLI's `ssh://` transport builds its own."""
    if not record.exists():
        return []
    calls = [entry.split("\x1f")[:-1] for entry in record.read_text().split("\x1e") if entry]
    return [argv for argv in calls if "dial-stdio" not in " ".join(argv)]


@dataclass(frozen=True)
class Finished:
    returncode: int | None
    output: str
    elapsed: float


def _run(argv: list[str], bin_dir: Path, alias: str = ALIAS) -> Finished:
    """`argv` in a child aimed at `alias`, as a production invocation is:
    the suite's socket-cache opt-out is dropped, so the probe is cached as
    it is outside the tests, and a DOCKER_HOST of unix:// cannot answer the
    probe without any ssh."""
    dropped = {"DOCKER_HOST", "CASSINI_LOCAL", "CASSINI_NO_SOCKET_CACHE", "PYTEST_ADDOPTS"}
    env = {k: v for k, v in os.environ.items() if k not in dropped and not k.startswith("PYTEST_XDIST")}
    env["REMOTE_TEST_HOST"] = alias
    env["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
    env["PYTHONPATH"] = str(ROOT)
    started = time.monotonic()
    child = subprocess.Popen(
        argv,
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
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
        return Finished(None, out, time.monotonic() - started)
    return Finished(child.returncode, out, time.monotonic() - started)


def _cassini(*args: str) -> list[str]:
    script = Path(sys.executable).parent / "cassini"
    assert script.exists(), f"no cassini console script beside {sys.executable}"
    return [str(script), *args]


def _docker_socket() -> list[str]:
    return [sys.executable, "-c", "from cassini import identity; print(identity.docker_socket())"]


def _hung(done: Finished, what: str) -> str:
    return f"{what} was still running after {CHILD_TIMEOUT_S}s and was killed: it hangs.\n{done.output}"


@pytest.mark.parametrize("shape", DARK_SHAPES)
def test_a_command_against_a_dark_host_exits_nonzero_naming_it_within_its_bound(tmp_path, silent_host, shape):
    bin_dir = _dark_alias(tmp_path, shape, silent_host)

    done = _run(_cassini("containers"), bin_dir)

    assert done.returncode is not None, _hung(done, f"`cassini containers` against a host that {shape}")
    assert done.returncode != 0, f"`cassini containers` exited 0 against a host that {shape}:\n{done.output}"
    assert ALIAS in done.output, f"the report does not name the host:\n{done.output}"
    assert done.elapsed < COMMAND_BOUND_S, (
        f"`cassini containers` took {done.elapsed:.1f}s against a host that {shape}; its bound is "
        f"{COMMAND_BOUND_S}s:\n{done.output}"
    )
    calls = _ssh_calls(tmp_path / "ssh_argv")
    assert calls, "cassini made no ssh of its own"
    for argv in calls:
        assert any(a.startswith("ConnectTimeout=") for a in argv), f"an ssh without a ConnectTimeout: {argv}"
        assert "BatchMode=yes" in argv, f"an ssh without BatchMode: {argv}"


@pytest.mark.parametrize("shape", DARK_SHAPES)
def test_the_socket_probe_against_a_dark_host_ends_within_its_bound(tmp_path, silent_host, shape):
    bin_dir = _dark_alias(tmp_path, shape, silent_host)

    done = _run(_docker_socket(), bin_dir)

    assert done.returncode is not None, _hung(done, f"the socket probe against a host that {shape}")
    assert done.returncode == 0, done.output
    assert done.output.strip().splitlines()[-1:] == [DEGRADED_SOCKET], done.output
    assert done.elapsed < PROBE_BOUND_S, (
        f"the socket probe took {done.elapsed:.1f}s against a host that {shape}; its bound is {PROBE_BOUND_S}s"
    )


def test_the_socket_probe_against_a_host_that_answers_then_hangs_ends_within_its_bound(short_dir):
    sshd, server = _start_sshd(short_dir, force_command="sleep 600")
    try:
        bin_dir, _, record = _alias(short_dir, ALIAS, _key_alias_body(sshd, sshd.client_key, "  ControlMaster no\n"))

        done = _run(_docker_socket(), bin_dir)
    finally:
        _stop(server)

    assert done.returncode is not None, _hung(done, "the socket probe against a host that answers, then hangs")
    assert done.returncode == 0, done.output
    assert done.output.strip().splitlines()[-1:] == [DEGRADED_SOCKET], done.output
    assert done.elapsed < PROBE_BOUND_S, (
        f"the socket probe took {done.elapsed:.1f}s against a host that answers, then hangs; "
        f"its bound is {PROBE_BOUND_S}s"
    )
    assert _ssh_calls(record), "the probe never reached ssh"


# Opens a real system SSH master to the test's isolated localhost sshd.
# The network marker keeps all assertions in the normal fast batch.
@pytest.mark.network
def test_batch_mode_rides_a_control_master_that_is_already_up(short_dir):
    """The alias names no key that logs in, so the probe can only answer
    through the master opened beforehand with the real key: the reply is the
    box's own socket, under the XDG_RUNTIME_DIR its session was given, and
    not the default a probe that could not be taken falls back to."""
    sshd, server = _start_sshd(short_dir)
    # The box's docker.sock: a listening socket, as a daemon's is. The probe
    # only asks that it exist as a socket.
    box_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    box_socket.bind(str(sshd.xdg_runtime_dir / "docker.sock"))
    box_socket.listen(1)
    muxed = "muxed-host"
    body = _key_alias_body(
        sshd,
        short_dir / "no-such-key",
        f"  ControlMaster auto\n  ControlPath {short_dir}/cm-%C\n  ControlPersist no\n",
    )
    bin_dir, config, record = _alias(short_dir, muxed, body)
    real_ssh = shutil.which("ssh")
    assert real_ssh
    master = [real_ssh, "-F", str(config)]
    try:
        opened = subprocess.Popen(
            [*master, "-i", str(sshd.client_key), "-M", "-N", "-f", muxed],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        _, err = opened.communicate(timeout=30)
        assert opened.returncode == 0, f"the master did not open: {err}"
        checked = subprocess.Popen([*master, "-O", "check", muxed], stderr=subprocess.PIPE, text=True)
        _, err = checked.communicate(timeout=10)
        assert checked.returncode == 0, f"no master is up: {err}"

        done = _run(_docker_socket(), bin_dir, alias=muxed)
    finally:
        subprocess.Popen([*master, "-O", "exit", muxed], stderr=subprocess.DEVNULL).wait(timeout=10)
        box_socket.close()
        _stop(server)

    assert done.returncode == 0, done.output
    assert done.output.strip().splitlines()[-1:] == [str(sshd.xdg_runtime_dir / "docker.sock")], (
        f"the probe did not answer through the master:\n{done.output}"
    )
    [argv] = _ssh_calls(record)
    assert "BatchMode=yes" in argv, f"the probe's ssh did not carry BatchMode: {argv}"


def test_a_command_that_runs_past_the_connect_bound_still_completes(short_dir):
    """Negative: the connect bound ends a box that does not answer, never a
    command that is still working. A remote command with no overall timeout
    of its own, as a box build or a sync has, runs past SSH_CONNECT_TIMEOUT_S
    and finishes."""
    seconds = SSH_CONNECT_TIMEOUT_S + 2
    sshd, server = _start_sshd(short_dir, force_command=f"sh -c 'sleep {seconds}; echo finished'")
    try:
        bin_dir, _, record = _alias(short_dir, ALIAS, _key_alias_body(sshd, sshd.client_key, "  ControlMaster no\n"))
        script = (
            "from cassini import runtime; "
            f"print(runtime.ensure_box_directory({str(short_dir / 'probe')!r}, "
            "host=runtime.host()).stdout.strip())"
        )

        done = _run([sys.executable, "-c", script], bin_dir)
    finally:
        _stop(server)

    assert done.returncode == 0, done.output
    assert done.output.strip().splitlines()[-1:] == ["finished"], done.output
    assert done.elapsed >= seconds, f"the command ended after {done.elapsed:.1f}s, before its own {seconds}s"
    [argv] = _ssh_calls(record)
    assert any(a.startswith("ConnectTimeout=") for a in argv), f"the ssh carried no ConnectTimeout: {argv}"
