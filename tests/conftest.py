"""Shared fixtures.

Deliberately thin. Nothing here may reach THE BOX: no ssh, no production
daemon, no network. Anything that needs a live daemon belongs behind a marker
and a real integration harness, not in here pretending to be a unit test.

## Why the scenario fixtures are re-exported here

`tests/worlds.py` owns the scenario harness (cassini-qay.2) and its fixtures are
session-scoped: ONE isolated dind daemon, ~17s to become ready, with all eight
worlds inside it. A fixture's cache is keyed on where it is DEFINED, and a
fixture function imported into three test modules is three definitions — so the
first wiring started three daemons and built the worlds three times, 174s
instead of 60s. Defined once, here, they are one.

They reach docker only when a test actually asks for them, they start their own
empty daemon rather than touching this machine's, and they refuse outright
(capture.DaemonRefused, never a skip) any daemon that is not the one they
started. The rule this file's first line states — no test may reach the box —
is preserved by the harness, not weakened by the re-export.

`world`, the fleet suites' one fake fleet (tests/fleet_world.py,
cassini-2i57.8), is re-exported for the other reason: one definition, asked
for by name, instead of a fixture copied into every fleet suite.
"""

import contextlib
import functools
import hashlib
import inspect
import json
import os
import pathlib
import pwd
import shlex
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator
from typing import NamedTuple

import pytest

from cassini import identity, lifecycle, reap, runtime, state, supervisor
from tests import fleet_box
from tests.fleet_world import world  # noqa: F401
from tests.worlds import built_worlds, poll, runs, scenario_daemon  # noqa: F401


@pytest.fixture(autouse=True)
def inline_fleet_preparation(monkeypatch):
    """In-process launch tests fake the worker process boundary.

    They install Python launch/probe doubles that a real child cannot inherit.
    Background preparation's process tests start a separate CLI and exercise
    real lock transfer, detached return and durable worker outcomes there.
    """
    from cassini import main

    monkeypatch.setattr(main, "_background_fleet_preparation", lambda *args: False)


# The stub identity every non-capture/tui/network/test_verified_daemon.py test
# sees from verified_daemon() (see _default_verified_daemon below). Named here,
# not just inline in the lambda, so tests/test_guards_capture_fixture_daemon_
# identity.py can import the SAME literal rather than duplicating it -- a
# fixture that happens to carry this exact string is not a coincidence, it is
# evidence someone hand-typed the replay stub's own value into a file that is
# supposed to hold nothing but real daemon replies (cassini-r58o).
REPLAY_STUB_DAEMON_NAME = "cassini-test-daemon"


def pytest_configure(config):
    """Make this worker's answers independent of the order it happened to get.

    Runs once per worker process, before collection, so it is in force for
    every test including the first one — which an autouse fixture would not be
    for anything that happens at import or collection time.

    1. Turn OFF identity.docker_socket()'s process-global cache. Not "clear it
       between tests": OFF. Clearing scopes the leak to one test instead of
       removing it, and the property we actually want is that no test CAN see a
       value another test resolved. cassini-5qh is the third landing of this
       leak, and both earlier fixes were correct-but-scoped, which is exactly
       how it came back. The production optimisation is untouched and keeps its
       own test (tests/test_identity.py).

    2. Register the socket resolver explicitly. runtime._box_docker_endpoint()
       falls back to the rootful `ssh://{host}` shape when NO resolver is
       registered, and registration is otherwise an import side effect of
       cassini.main (main.py:78) — so "has this worker imported main yet"
       silently changed the answer, and --dist loadscope decides that per
       worker. Wiring it here makes every worker start identically.

       Used to also register docker_socket_reading() alongside
       docker_socket() (cassini-lq6m), mirroring main.py's own pair, so a
       test that reached runtime.ensure_context() through the production
       resolver chain saw the same wiring a real invocation did.
       ensure_context() is deleted (identity roadmap step 2, cassini-i388),
       so there is no second half left to register.
    """
    os.environ[identity.CACHE_OPT_OUT] = "1"
    runtime.set_socket_resolver(identity.docker_socket)


# The exact list `.githooks/pre-commit` (ad6a895) unsets before `make quality`
# runs -- git exports these into a pre-commit hook's environment ONLY when the
# commit runs from a LINKED worktree, and a `git init`/`git commit` shelled out
# to from a tmp_path fixture that inherits them silently retargets the REAL
# repo's gitdir instead of its own (cassini-84's reproduction). The hook-level
# unset closes the hole at the one place it matters today; this list is the
# belt-and-braces follow-up (cassini-ux57) so the four tests that shell out to
# a real git init/commit (test_per_repo_facts.py, test_repo.py,
# test_supervisor.py via supervisor.prepare_run_dir(), test_wrapper_behaviour.py)
# stay safe regardless of what invoked pytest.
GIT_ENV_LEAK_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG_PARAMETERS",
)


def scrubbed_git_env() -> dict[str, str]:
    """A copy of the current environment with the GIT_DIR-leak variables
    removed, for a test's own `subprocess.run(["git", ...], env=...)` calls."""
    return {k: v for k, v in os.environ.items() if k not in GIT_ENV_LEAK_VARS}


_real_subprocess_run = subprocess.run  # captured once, before any test can patch it
_real_popen_init = subprocess.Popen.__init__
_POPEN_SIGNATURE = inspect.signature(_real_popen_init)


def _reaches_the_network(argv) -> bool:
    """What the fast batch counts as network access: `ssh` as an argv element,
    a direct ssh or a bare `-e ssh` hop, or an `-e` value that starts an ssh,
    as sync.py's bounded hop `-e "ssh -o ConnectTimeout=..."` does
    (cassini-u1yd). An ordinary test is refused it (_guarded_subprocess_run);
    a `network`-marked test gets it bounded (_bounded_subprocess_run)."""
    if not isinstance(argv, list):
        return False
    if "ssh" in argv:
        return True
    pairs = zip(argv, argv[1:], strict=False)
    return any(flag == "-e" and isinstance(hop, str) and hop.split()[:1] == ["ssh"] for flag, hop in pairs)


# The bounds on every real ssh a `network`-marked test makes (cassini-2i57.21).
# ConnectTimeout bounds the TCP connect, the ssh banner and a ControlMaster's
# hello (measured against OpenSSH 10.0) and nothing after the session opens,
# so each call has an overall timeout as well. A probe runs `true` and needs
# no more than a connect; no call in a fast-batch test should need more than
# the call bound.
SSH_CONNECT_TIMEOUT_S = 5
SSH_PROBE_TIMEOUT_S = 15
SSH_CALL_TIMEOUT_S = 30
SSH_BOUNDS = ("-o", f"ConnectTimeout={SSH_CONNECT_TIMEOUT_S}", "-o", "BatchMode=yes")
_BOUND_OPTIONS = (("ConnectTimeout", str(SSH_CONNECT_TIMEOUT_S)), ("BatchMode", "yes"))
# What ssh prints when the host never answered, as opposed to a host that
# answered and refused (a key, a changed host key): only these skip. A host
# that answers but turns the key away runs the test, whose own call then
# fails, so a broken key cannot turn the network tests green unseen.
_NO_ANSWER = (
    "timed out",
    "connection refused",
    "connection reset",
    "connection closed",
    "no route to host",
    "network is unreachable",
    "host is down",
    "could not resolve hostname",
    "name or service not known",
    "nodename nor servname",
    "kex_exchange_identification",
    "broken pipe",
)
# ssh's options that take a value (ssh(1)), skipped to find the destination.
_SSH_OPTIONS_WITH_A_VALUE = frozenset("BbcDEeFIiJLlmOoPpQRSWw")


def ssh_destination(argv: list[str]) -> str | None:
    """The host an argv that reaches the network addresses: a direct ssh's
    first argument that is not an option or an option's value, or the host
    of rsync's `[user@]host:path`. None when there is none to name."""
    if argv[0] == "ssh":
        rest = iter(argv[1:])
        for arg in rest:
            if arg == "--":
                return next(rest, None)
            if arg.startswith("-"):
                if len(arg) == 2 and arg[1] in _SSH_OPTIONS_WITH_A_VALUE:
                    next(rest, None)
                continue
            return arg
        return None
    for arg in argv[1:]:
        if ":" in arg and not arg.startswith(("-", "/")):
            return arg.split(":", 1)[0].rpartition("@")[2]
    return None


def _why_unreachable(host: str) -> str | None:
    """Why `host` does not answer a bounded ssh, or None when it does. The
    probe goes through the same ssh configuration as the test's own calls,
    a ControlMaster included, so a wedged master fails it too."""
    probe = ["ssh", *SSH_BOUNDS, host, "true"]
    try:
        done = _real_subprocess_run(
            probe,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=SSH_PROBE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return f"no answer within {SSH_PROBE_TIMEOUT_S}s"
    if done.returncode == 0:
        return None
    if not any(sign in done.stderr.lower() for sign in _NO_ANSWER):
        # It answered and refused (or failed for a reason that is not "no
        # answer"): the test's own call runs and reports it.
        return None
    said = done.stderr.strip().splitlines()
    return f"exit {done.returncode}: {said[-1] if said else 'nothing on stderr'}"


def _with_bounds(argv: list[str]) -> list[str]:
    """`argv` (a direct ssh) with each of _BOUND_OPTIONS added unless the
    caller already sets it: ssh takes the first value it sees, so a bound
    put in front would silently override the caller's own `-o` value."""
    named = set()
    for i, arg in enumerate(argv):
        value = argv[i + 1] if arg == "-o" and i + 1 < len(argv) else arg[2:] if arg.startswith("-o") else None
        if value:
            named.add(value.split("=", 1)[0].strip().lower())
    added = [part for key, val in _BOUND_OPTIONS if key.lower() not in named for part in ("-o", f"{key}={val}")]
    return [argv[0], *added, *argv[1:]]


def _bounded_subprocess_run(argv, *args, answered: dict[str, str | None], **kwargs):
    """subprocess.run for a `network`-marked test: every call that reaches the
    network is bounded, and a host that does not answer skips the test, naming
    the host (cassini-2i57.21).

    worker-vm's alias goes through a ProxyJump and a ControlMaster, and once
    hung every ssh on the machine; the rsync test in test_file_consumers.py,
    whose first ssh (the socket probe in identity._resolve_docker_socket())
    has no bound at all, then stalled a `make quality-fast` run for 10.5
    minutes.

    The first time a test reaches a host, a bounded `ssh host true` asks
    whether it answers (`answered` remembers it for the rest of the test);
    when it does not, the test is skipped with ssh's reason. Deciding by probe
    rather than by the call's own exit 255 keeps a remote command that exits
    255 from being taken for an unreachable host. Then the call runs with
    SSH_BOUNDS after a direct `ssh` and its timeout capped at
    SSH_CALL_TIMEOUT_S, a caller's shorter timeout kept. rsync's argv is not
    rewritten (tests assert on it), so its hop gets the probe and the cap.
    A host that answered and then stops is a bounded failure, raised to the
    caller as subprocess.TimeoutExpired, not a skip.

    pytest.skip raises a BaseException, so production code catching
    Exception around the call cannot swallow it.
    """
    if not _reaches_the_network(argv):
        return _real_subprocess_run(argv, *args, **kwargs)
    host = ssh_destination(argv)
    if host is not None:
        if host not in answered:
            answered[host] = _why_unreachable(host)
        if answered[host] is not None:
            pytest.skip(
                f"{host} did not answer ssh (ConnectTimeout={SSH_CONNECT_TIMEOUT_S}s, "
                f"{SSH_PROBE_TIMEOUT_S}s overall): {answered[host]}"
            )
    if argv[0] == "ssh":
        argv = _with_bounds(argv)
    timeout = kwargs.get("timeout")
    kwargs["timeout"] = SSH_CALL_TIMEOUT_S if timeout is None else min(timeout, SSH_CALL_TIMEOUT_S)
    return _real_subprocess_run(argv, *args, **kwargs)


def _refuse_ssh_argv(argv):
    """The same direct SSH/rsync policy for run and streaming processes."""
    if _reaches_the_network(argv):
        raise RuntimeError(
            "network access blocked in the fast batch (cassini-ufr) -- this "
            f"test's subprocess call reaches the network: {argv!r}. Stub "
            "what you meant to stub (set CASSINI_LOCAL=1, or mock the "
            "function that builds this argv), or mark the test 'network' if "
            "it genuinely needs a live round trip outside 'capture'/'tui'."
        )


def _guarded_subprocess_run(argv, *args, **kwargs):
    """Block only the actual network hop, never a local subprocess.

    `run_remote()` builds `["bash", "-c", cmd]` when CASSINI_LOCAL=1/on the
    workload host, and `["ssh", host, cmd]` otherwise -- only the second one
    touches a network. `sync.py`'s rsync takes the same fork one level up,
    adding an `-e` ssh hop to its argv when not local. Blocking
    `run_remote`/`docker_cli` themselves (an earlier version of this guard)
    was the wrong boundary: several tests deliberately set CASSINI_LOCAL=1 and
    run a REAL local subprocess against a fake `docker` on PATH (see
    tests/test_lifecycle.py's `docker_argv` fixture) -- calling the real
    function locally, reaching no network at all, and a blanket function
    replacement broke every one of them.
    """
    _refuse_ssh_argv(argv)
    if _DOCKER_SSH_GUARDS and _names_docker(argv):
        return _docker_cli_without_ssh(argv, *args, **kwargs)
    return _real_subprocess_run(argv, *args, **kwargs)


def _resolved(program: str, path: str | None = None, cwd=None) -> str | None:
    """The real path of the `program` a PATH lookup finds, or None."""
    if cwd is not None:
        cwd = os.fsdecode(cwd)
        if os.path.dirname(program) and not os.path.isabs(program):
            program = os.path.join(cwd, program)
        if path is not None:
            path = os.pathsep.join(p if os.path.isabs(p) else os.path.join(cwd, p) for p in path.split(os.pathsep))
    found = shutil.which(program, path=path)
    return os.path.realpath(found) if found else None


# The docker CLI the suite started with, before any test put its own first on
# PATH (cassini-2i57.33).
_REAL_DOCKER = _resolved("docker")
_REAL_RSYNC = _resolved("rsync")

# What a docker CLI finds first on its PATH in an ordinary fast-batch test
# (cassini-2i57.33): it writes down the hop it was asked to make, to the record
# file the guard names for that call, and refuses it at once, as a host that
# never answers would only after its timeout.
_REFUSING_SSH = """\
#!/bin/sh
printf '%s\\n' "$*" >> "$CASSINI_FAST_BATCH_SSH_REFUSED"
echo "network access blocked in the fast batch (cassini-2i57.33): ssh $*" >&2
exit 255
"""


class _DockerSshGuard(NamedTuple):
    """One open `refusing_docker_ssh()`: where the refusing ssh lives, the
    directory whose ssh is a test's own, refused hops, and open Popen records."""

    bin: pathlib.Path
    tests_own: str
    refused: list[str]
    pending: list[tuple[list[str], pathlib.Path]]


# Innermost last, as _HOME_GUARDS below.
_DOCKER_SSH_GUARDS: list[_DockerSshGuard] = []


@contextlib.contextmanager
def refusing_docker_ssh(root: pathlib.Path, tests_own: pathlib.Path) -> Iterator[list[str]]:
    """While open, a real docker CLI run through either process guard finds
    the refusing ssh first on its PATH, unless the ssh it would find is one
    the test put inside `tests_own`. Yields the list each refused hop is added
    to; what a refusal does to the test is the opener's to decide.

    `root` holds the refusing ssh and each call's record file."""
    ssh = root / "bin" / "ssh"
    if not ssh.exists():
        ssh.parent.mkdir(parents=True, exist_ok=True)
        ssh.write_text(_REFUSING_SSH)
        ssh.chmod(0o755)
    guard = _DockerSshGuard(ssh.parent, os.path.realpath(tests_own), [], [])
    guards = _DOCKER_SSH_GUARDS  # the list this frame joined, even if a test rebinds the name
    guards.append(guard)
    try:
        yield guard.refused
    finally:
        try:
            for argv, record in guard.pending:
                _collect_docker_ssh(guard, argv, record)
        finally:
            guards.remove(guard)


def _names_docker(argv) -> bool:
    return isinstance(argv, list | tuple) and bool(argv) and os.path.basename(str(argv[0])) == "docker"


def _tests_own_ssh(ssh, guard):
    return ssh is not None and _inside(ssh, (guard.tests_own,)) and not _inside(ssh, (str(guard.bin),))


def _process_env(env):
    # POSIX Popen accepts byte keys/values too; decoding with surrogateescape
    # preserves their exec representation while applying the same policy.
    return {os.fsdecode(k): os.fsdecode(v) for k, v in (os.environ if env is None else env).items()}


def _shell_words(source):
    """Keep operator identity before decoding quotes/escapes with shlex.

    A quoted semicolon is an argument, even though its decoded value is
    identical to a command separator. Inline '#' is part of a shell word;
    comments begin only at an unquoted word boundary.
    """
    start = None
    quote = None
    i = 0
    while i < len(source):
        char = source[i]
        if quote:
            if char == quote:
                quote = None
            elif char == "\\" and quote == '"':
                i += 1
        elif char in "'\"":
            if start is None:
                start = i
            quote = char
        elif char == "\\":
            if start is None:
                start = i
            i += 1
        elif char in " \t\r\n;&|":
            if start is not None:
                yield shlex.split(source[start:i], comments=False)[0], False
                start = None
            if char in "\n;&|":
                yield char, True
        elif char == "#" and start is None:
            end = source.find("\n", i)
            if end < 0:
                return
            i = end - 1
        elif start is None:
            start = i
        i += 1
    if start is not None:
        yield shlex.split(source[start:], comments=False)[0], False


def _literal_commands(args, shell, env, executable=None):
    """Popen shell sequences execute their FIRST element as shell source.

    Keep the real args untouched; interpret literal command separators,
    exec/env prefixes and assignments only for the process guard.
    """
    argv = [os.fsdecode(a) for a in args] if isinstance(args, list | tuple) else [os.fsdecode(args)]
    commands = [argv]
    if shell:
        commands = [[]]
        for token, operator in _shell_words(argv[0] if argv else ""):
            if operator:
                commands.append([])
            else:
                commands[-1].append(token)
    elif argv and executable is not None:
        argv[0] = os.fsdecode(executable)
    result = []
    ambient = dict(env)
    ambient_masked = False
    protected_keys = {"PATH", "CASSINI_FAST_BATCH_SSH_REFUSED"}
    for command in commands:
        effective = dict(ambient)
        masked = ambient_masked
        if shell and command[:1] == ["export"]:
            for assignment in command[1:]:
                key, equal, value = assignment.partition("=")
                if equal and key.isidentifier():
                    ambient[key] = value
                    ambient_masked |= key in protected_keys
            continue
        if shell and command[:1] == ["unset"]:
            for key in command[1:]:
                ambient.pop(key, None)
                ambient_masked |= key in protected_keys
            continue
        while command:
            key, equal, value = command[0].partition("=")
            if equal and key.isidentifier():
                effective[key] = value
                masked |= key in protected_keys
                command.pop(0)
            elif os.path.basename(command[0]) == "env" or (shell and command[0] == "exec"):
                prefix = os.path.basename(command.pop(0))
                while command and command[0].startswith("-"):
                    flag = command[0]
                    if flag == "--":
                        command.pop(0)
                        break
                    if flag in ("-", "-i", "--ignore-environment") and prefix == "env":
                        effective.clear()
                        masked = True
                    elif flag in ("-u", "--unset") and prefix == "env" and len(command) > 1:
                        command.pop(0)
                        removed = command.pop(0)
                        effective.pop(removed, None)
                        masked |= removed in protected_keys
                        continue
                    elif flag.startswith("--unset=") and prefix == "env":
                        removed = flag.partition("=")[2]
                        effective.pop(removed, None)
                        masked |= removed in protected_keys
                    elif flag.startswith("-u") and len(flag) > 2 and prefix == "env":
                        removed = flag[2:]
                        effective.pop(removed, None)
                        masked |= removed in protected_keys
                    elif flag == "-a" and prefix == "exec" and len(command) > 1:
                        command.pop(0)
                        command.pop(0)
                        continue
                    elif flag in ("-c", "-l") and prefix == "exec":
                        if flag == "-c":
                            effective.clear()
                            masked = True
                    else:
                        break
                    command.pop(0)
            else:
                break
        if command:
            result.append((command, effective, masked))
        elif shell:
            ambient = effective
            ambient_masked = masked
    return result


def _rsync_ssh_host(argv):
    """Remote-shell operands, excluding local paths and daemon-protocol URLs."""
    valued = {
        "--rsh",
        "--rsync-path",
        "--suffix",
        "--backup-dir",
        "--chmod",
        "--compare-dest",
        "--copy-dest",
        "--link-dest",
        "--files-from",
        "--include",
        "--exclude",
        "--include-from",
        "--exclude-from",
        "--filter",
        "--partial-dir",
        "--temp-dir",
        "--out-format",
        "--log-file",
        "--log-file-format",
        "--password-file",
        "--port",
        "--address",
        "--sockopts",
        "--contimeout",
        "--timeout",
        "--bwlimit",
        "--max-delete",
        "--min-size",
        "--max-size",
        "--block-size",
        "--compress-level",
        "--compress-choice",
        "--checksum-choice",
        "--checksum-seed",
        "--skip-compress",
        "--usermap",
        "--groupmap",
        "--chown",
        "--max-alloc",
        "--remote-option",
        "--iconv",
        "--write-batch",
        "--only-write-batch",
        "--read-batch",
        "--stop-at",
        "--stop-after",
        "--time-limit",
        "--early-input",
    }
    operands = []
    options = True
    i = 1
    while i < len(argv):
        arg = argv[i]
        if options and arg == "--":
            options = False
        elif options and arg.startswith("--"):
            if "=" not in arg and arg in valued:
                i += 1
        elif options and arg.startswith("-") and arg != "-":
            for offset, flag in enumerate(arg[1:], 2):
                if flag in "efBTM@":
                    if offset == len(arg):
                        i += 1
                    break
        else:
            operands.append(arg)
        i += 1
    for operand in operands:
        if operand.startswith("rsync://"):
            continue
        bracket = operand.find("[")
        colon = operand.find("]:") + 1 if bracket >= 0 else operand.find(":")
        if colon <= 0 or "/" in operand[:colon] or operand[colon : colon + 2] == "::":
            continue
        return operand[:colon].rpartition("@")[2].strip("[]")
    return None


def _docker_ssh_env(argv, env, cwd=None):
    """The existing real-CLI/test-owned-ssh policy, shared by run and Popen."""
    guard = _DOCKER_SSH_GUARDS[-1]
    env = _process_env(env)
    path = env.get("PATH", os.defpath)
    ssh = _resolved("ssh", path, cwd)
    if (
        _REAL_DOCKER is None
        or _resolved(str(argv[0]), path, cwd) != _REAL_DOCKER
        or ssh is None
        or _tests_own_ssh(ssh, guard)
    ):
        return None
    record = guard.bin.parent / f"{uuid.uuid4().hex}.refused"
    env["PATH"] = f"{guard.bin}{os.pathsep}{path}"
    env["CASSINI_FAST_BATCH_SSH_REFUSED"] = str(record)
    return env, record


def _collect_docker_ssh(guard, argv, record):
    hops = list(dict.fromkeys(record.read_text().splitlines())) if record.exists() else []
    record.unlink(missing_ok=True)
    if not hops:
        return None
    said = f"`{shlex.join(map(str, argv))}` ran " + ", ".join(f"`ssh {hop}`" for hop in hops)
    guard.refused.append(said)
    return said


def _docker_ssh_target(argv, env, cwd=None):
    """Preflight the CLI's host/context without starting a process.

    Only global flags select the endpoint: an ssh:// argument to a local
    `context create`, or an environment passed to `docker run`, is data.
    The refusing ssh remains the backstop for plugins with their own stores.
    """
    config = env.get("DOCKER_CONFIG") or os.path.join(env.get("HOME", os.path.expanduser("~")), ".docker")
    host = context = None
    i = 1
    while i < len(argv) and argv[i].startswith("-"):
        arg = argv[i]
        if arg in ("--version", "-v", "--help", "-h"):
            return None
        key, equal, value = arg.partition("=")
        if key in ("--host", "-H", "--context", "-c", "--config"):
            if not equal:
                i += 1
                if i == len(argv):
                    return None  # invalid CLI: no connection possible
                value = argv[i]
            if key in ("--host", "-H"):
                host = value
            elif key in ("--context", "-c"):
                context = value
            else:
                config = value
        elif arg.startswith("-H"):
            host = arg[2:]
        elif arg.startswith("-c"):
            context = arg[2:]
        elif key in ("--log-level", "-l", "--tlscacert", "--tlscert", "--tlskey") and not equal:
            i += 1
        i += 1
    command = argv[i:]
    if not command or command[0] in ("context", "help", "completion") or command[:2] == ["buildx", "version"]:
        return None

    def read(path):
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {}

    root = pathlib.Path(config)
    if cwd is not None and not root.is_absolute():
        root = pathlib.Path(os.fsdecode(cwd)) / root
    host = host or env.get("DOCKER_HOST")
    # Docker's backward-compatible host selection precedes the context env;
    # an explicit --context still wins over either environment variable.
    context = context or (None if host else env.get("DOCKER_CONTEXT"))
    if not context and not host:
        context = read(root / "config.json").get("currentContext")
    if context and context != "default":
        digest = hashlib.sha256(context.encode()).hexdigest()
        meta = read(root / "contexts" / "meta" / digest / "meta.json")
        host = meta.get("Endpoints", {}).get("docker", {}).get("Host", "")
    if host and host.startswith("ssh://"):
        return host
    if command[:2] == ["buildx", "ls"]:
        for path in (root / "contexts" / "meta").glob("*/meta.json"):
            host = read(path).get("Endpoints", {}).get("docker", {}).get("Host", "")
            if host.startswith("ssh://"):
                return host
    return None


@functools.wraps(_real_popen_init)
def _guarded_popen_init(self, args, *popen_args, **kwargs):
    """Refuse before Popen creates pipes or an OS child; keep the Popen type.

    Binding the original signature also covers positional env/executable
    arguments. Allowed calls use the original constructor and lifecycle.
    """
    # The wrapper already requires self/args; map the optional parameters.
    bound = _POPEN_SIGNATURE.bind_partial(self, args, *popen_args, **kwargs)
    env = bound.arguments.get("env")
    cwd = bound.arguments.get("cwd")
    child_env = os.environ if env is None else _process_env(env)
    shell = bound.arguments.get("shell", False)
    protected_call = False
    for argv, effective, masked in _literal_commands(args, shell, child_env, bound.arguments.get("executable")):
        executable = argv[0]
        argv[0] = os.path.basename(executable)
        if argv[0] == "ssh" and _DOCKER_SSH_GUARDS:
            ssh = _resolved(executable, effective.get("PATH", os.defpath), cwd)
            if _tests_own_ssh(ssh, _DOCKER_SSH_GUARDS[-1]):
                argv[0] = ssh  # the test's local executable, as the run guard sees it
        if argv[0] == "ssh":
            try:
                _refuse_ssh_argv(argv)
            except RuntimeError:
                if _DOCKER_SSH_GUARDS:
                    _DOCKER_SSH_GUARDS[-1].refused.append(f"(cassini-g1lt) Popen refused SSH: {shlex.join(argv)}")
                raise
        if not _DOCKER_SSH_GUARDS:
            continue
        guard = _DOCKER_SSH_GUARDS[-1]
        if argv[0] == "rsync" and _resolved(executable, effective.get("PATH", os.defpath), cwd) == _REAL_RSYNC:
            host = _rsync_ssh_host(argv)
            if host:
                said = f"(cassini-g1lt) Popen rsync selects SSH host {host}: {shlex.join(argv)}"
                guard.refused.append(said)
                raise RuntimeError(f"network access blocked in the fast batch: {said}")
        if not _names_docker(argv):
            continue
        # run() already installed a refusing ssh and owns its record. Reuse
        # that protection so existing run callers keep their refusal evidence.
        if effective.get("CASSINI_FAST_BATCH_SSH_REFUSED") and _resolved(
            "ssh", effective.get("PATH"), cwd
        ) == os.path.realpath(guard.bin / "ssh"):
            continue
        # Resolve using the original executable, not the basename used above
        # to recognize absolute ssh/docker names.
        docker_argv = list(argv)
        docker_argv[0] = executable
        if masked:
            program = _resolved(executable, effective.get("PATH", os.defpath), cwd)
            ssh = _resolved("ssh", effective.get("PATH", os.defpath), cwd)
            owned_docker = program and program != _REAL_DOCKER and _inside(program, (guard.tests_own,))
            if owned_docker or _tests_own_ssh(ssh, guard):
                continue
            # The original shell/env argv executes AFTER outer Popen env is
            # applied. It would remove the shim or its record, so installing
            # either only on Popen is insufficient, including for plugins.
            said = f"(cassini-g1lt) Popen cannot retain refusing SSH through PATH/env masking: {shlex.join(argv)}"
            guard.refused.append(said)
            raise RuntimeError(f"network access blocked in the fast batch: {said}")
        prepared = _docker_ssh_env(docker_argv, effective, cwd)
        if prepared:
            protected, record = prepared
            target = _docker_ssh_target(argv, effective, cwd)
            if target:
                said = f"(cassini-g1lt) Popen {shlex.join(argv)} selects {target}"
                guard.refused.append(said)
                raise RuntimeError(f"network access blocked in the fast batch (cassini-g1lt): {said}")
            if not protected_call:
                outer_env = dict(child_env)
                outer_env["PATH"] = f"{guard.bin}{os.pathsep}{child_env.get('PATH', os.defpath)}"
                outer_env["CASSINI_FAST_BATCH_SSH_REFUSED"] = protected["CASSINI_FAST_BATCH_SSH_REFUSED"]
                bound.arguments["env"] = outer_env
                display = [os.fsdecode(a) for a in args] if isinstance(args, list | tuple) else [os.fsdecode(args)]
                guard.pending.append((display, record))
                protected_call = True
    return _real_popen_init(*bound.args, **bound.kwargs)


def _docker_cli_without_ssh(argv, *args, **kwargs):
    """Run a real docker CLI with no way to the network (cassini-2i57.33).

    The docker CLI runs ssh itself, found on its PATH, for every ssh:// daemon
    it talks to: DOCKER_HOST, `-H`, a context, and `docker buildx ls`, which
    asks the builder of every context there is. The argv is `["docker", ...]`,
    so _reaches_the_network() never saw it. Twelve unmarked tests reached
    worker-vm that way through daemon._cli's ssh:// DOCKER_HOST, and six more
    reached worker-vm and worker-a-vm through the `docker buildx ls` in
    verified_daemon()'s refusal message, with no DOCKER_HOST at all.

    So the guard does not predict where the CLI will connect. It puts the
    refusing ssh first on the CLI's PATH, names a record file for it, and runs
    the call; when the record shows the CLI ran ssh, the hop is added to the
    test's refusals and RuntimeError is raised, the way a direct ssh is. The
    refusal is recorded as well as raised because a raise alone hides too
    easily: production code catches Exception around docker calls, a test's
    `pytest.raises(RuntimeError)` would take it for the error it expects, and
    `docker buildx ls` exits 0 whatever its builders said.

    Left alone: a docker that is not the real CLI (a test's fake on PATH), a
    PATH with no ssh on it, and an ssh the test put there itself, none of
    which can reach a host.
    """
    prepared = _docker_ssh_env(argv, kwargs.get("env"), kwargs.get("cwd"))
    if prepared is None:
        return _real_subprocess_run(argv, *args, **kwargs)
    env, record = prepared
    guard = _DOCKER_SSH_GUARDS[-1]
    try:
        return _real_subprocess_run(argv, *args, **{**kwargs, "env": env})
    finally:
        said = _collect_docker_ssh(guard, argv, record)
        if said:
            raise RuntimeError(
                "network access blocked in the fast batch (cassini-2i57.33) -- this test's docker CLI "
                f"ran ssh, which reaches the network: {said}. The CLI makes that hop itself for an "
                "ssh:// daemon (DOCKER_HOST, -H, a context) and for every builder `docker buildx ls` "
                "asks. Aim it at no daemon (the `no_daemon` fixture) if the test needs none, or mark "
                "the test 'network' if it genuinely needs a live round trip outside 'capture'/'tui'."
            )


@pytest.fixture(autouse=True)
def _no_network_in_fast_batch(request, monkeypatch, tmp_path_factory):
    """The fast batch may not reach the network -- it exists to be fast and
    deterministic, and a real SSH round trip to worker-vm is neither
    (cassini-ufr: measured 47 tests, 63 probes against the naive "any
    run_remote() call" metric -- most turned out to be real LOCAL calls, see
    _guarded_subprocess_run's docstring).

    `capture`/`tui` tests are exempt -- their whole point is the real daemon.
    Everything else gets `subprocess.run` and `Popen.__init__` wrapped so an actual
    `ssh`-bound argv raises; a local `bash -c`/`docker ...` call proceeds
    exactly as it always did. This patches the true global `subprocess`
    module (every caller's `import subprocess` names the same module object),
    so there is no per-caller aliasing to chase the way there would be
    patching `run_remote` itself.

    A real docker CLI runs too, but with no way to the network
    (_docker_cli_without_ssh, cassini-2i57.33): when it runs ssh, the call
    raises and the test fails here at teardown, even if the raise was caught.
    Streaming Popen calls reject selected ssh:// endpoints before process
    creation (cassini-g1lt). Their refusing-ssh records cover plugins too,
    and are collected here without replacing Popen's type or wait methods.

    A test explicitly marked `network` gets `_bounded_subprocess_run`, with
    its own record of which hosts answered (cassini-2i57.21). As before,
    streaming Popen opt-ins keep their caller's lifetime/timeout contract.
    """
    if request.node.get_closest_marker("capture") or request.node.get_closest_marker("tui"):
        yield
        return
    if request.node.get_closest_marker("network"):
        monkeypatch.setattr(subprocess, "run", functools.partial(_bounded_subprocess_run, answered={}))
        yield
        return

    basetemp = tmp_path_factory.getbasetemp()
    with refusing_docker_ssh(basetemp / "refusing-ssh", basetemp) as refused:
        monkeypatch.setattr(subprocess, "run", _guarded_subprocess_run)
        monkeypatch.setattr(subprocess.Popen, "__init__", _guarded_popen_init)
        yield
    if refused:
        pytest.fail(
            "SSH access refused in the fast batch (cassini-2i57.33): " + "; ".join(refused),
            pytrace=False,
        )


@pytest.fixture
def no_daemon(monkeypatch, tmp_path):
    """The real docker CLI, aimed at no daemon, for a test that reaches docker
    on its way to what it tests and needs no daemon to answer.

    DOCKER_HOST at port 0, which nothing can listen on, so every connect
    fails in the kernel at once (cassini-1686: a bound port that is not
    listening makes macOS drop the SYN and each call wait on timers);
    runtime.docker_env() honours a deliberate tcp:// address off the box. An
    empty docker config of the test's own, so no context of the developer's
    is in reach. The CLI really runs and answers that it cannot connect, so
    no reply is made up (docs/architecture/test-strategy.md), and nothing
    reaches the box, which an unmarked test's docker CLI did through ssh
    before cassini-2i57.33."""
    config = tmp_path / "docker-config"
    config.mkdir()
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:0")
    monkeypatch.setenv("DOCKER_CONFIG", str(config))
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)


@pytest.fixture(autouse=True)
def _no_fleet_configured(tmp_path_factory, monkeypatch):
    """No test sees the fleet configuration of whoever runs the suite.

    With a ~/.config/cassini/fleet.toml present, every `cassini run` a test
    drives would place itself (cassini-9rx5.2): the fleet probe runs
    `cassini top --once` against each machine in a CHILD process, which the
    in-process ssh guard above never sees. Every test, capture and tui
    included, starts with no fleet; a fleet test names its own file.
    """
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(tmp_path_factory.getbasetemp() / "no-fleet.toml"))


@pytest.fixture(autouse=True)
def _no_secrets_files_of_the_developer(tmp_path_factory, monkeypatch):
    """No test reads the developer's own profile secrets files (cassini-ud13).

    Every launch reads `~/.config/cassini/<profile name>.env` for the names
    its profile forwards (cassini/forwarded.py), and salesagent's real file
    holds its GAM credentials. Each test gets an empty directory of its own
    instead; a test of the file writes its own. Child processes inherit it,
    so capture and tui are covered too, with no exemption."""
    monkeypatch.setenv("CASSINI_SECRETS_DIR", str(tmp_path_factory.mktemp("secrets")))


@pytest.fixture(autouse=True)
def _no_fleet_files_of_the_developer(tmp_path_factory, monkeypatch):
    """No test writes the developer's own fleet files (cassini-9rx5.21).

    Every fleet command that lists servers rewrites the ssh configuration
    (~/.ssh/cassini-fleet.conf, checked against ~/.ssh/config), and every
    `fleet up --apply` records the server numbers it handed out in the user's
    cache. Each test gets a directory of its own for both, so none writes the
    developer's ~/.ssh, reads their ~/.ssh/config, or inherits another test's
    numbers. A test that asserts on either names its own paths. So does
    every `fleet reconcile --apply`, which appends to the fleet's journal in
    ~/.local/state/cassini (cassini-2i57.23): each test gets its own.
    """
    own = tmp_path_factory.mktemp("fleet-files")
    monkeypatch.setenv("CASSINI_FLEET_SSH_CONFIG", str(own / "ssh" / "cassini-fleet.conf"))
    monkeypatch.setenv("CASSINI_FLEET_SERVER_NUMBERS", str(own / "server-numbers"))
    monkeypatch.setenv("CASSINI_FLEET_JOURNAL", str(own / "fleet-journal.jsonl"))


# uv's cache as the suite started: uv derives it from XDG_CACHE_HOME too, and
# a child `uv build` (tests/test_wheel_packaging.py) handed an empty one would
# fetch its build backend from the network.
_UV_CACHE = os.environ.get("UV_CACHE_DIR") or os.path.join(
    os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache"), "uv"
)


@pytest.fixture(autouse=True)
def _own_cassini_cache(request, tmp_path_factory, monkeypatch):
    """No test reads or writes the developer's own cassini cache
    (cassini-l52p).

    `$XDG_CACHE_HOME/cassini` (or `~/.cache/cassini`) holds where each worktree
    and each full run last launched (launchstamp.py), and under a fleet that
    record decides which machine a real `cassini status`, `logs` or `kill`
    reads. A test that launches would write it, and send the developer's next
    command to a host the test made up; the next test would read it too.
    Every cassini cache root (launchstamp, slots, results, sync, srccache,
    fleet.reconcile) reads XDG_CACHE_HOME when it is called, so each test gets
    a directory of its own for it. uv keeps the cache it started with.

    Same `capture`/`tui`/`network` exemption as the home-read guard below."""
    for marker in ("capture", "tui", "network"):
        if request.node.get_closest_marker(marker):
            yield
            return
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path_factory.mktemp("cache")))
    monkeypatch.setenv("UV_CACHE_DIR", _UV_CACHE)
    yield


class HomeRead(RuntimeError):
    """A test opened a path in the real home of whoever runs the suite.

    Not an OSError, so code that treats an unreadable file as absent does
    not take it for one."""


def _inside(path: str, roots: tuple[str, ...]) -> bool:
    return any(path == root or path.startswith(root.rstrip(os.sep) + os.sep) for root in roots)


def _homes() -> tuple[str, ...]:
    """The real home, by the password database and by HOME as the suite
    started, before any test points HOME elsewhere."""
    found = {os.path.realpath(home) for home in (pwd.getpwuid(os.getuid()).pw_dir, os.environ.get("HOME")) if home}
    return tuple(sorted(found - {os.sep}))


_HOMES = _homes()
# What under the home a test may open: this checkout, the Python it runs on,
# and every import path. Never a home itself, as sys.path holds the working
# directory when pytest runs from there. Not cassini's own cache: each test
# has one of its own (_own_cassini_cache).
_OPENABLE = tuple(
    sorted(
        {
            os.path.realpath(path)
            for path in (
                str(pathlib.Path(__file__).resolve().parents[1]),
                *sys.path,
                sys.prefix,
                sys.base_prefix,
            )
            if path
        }
        - set(_HOMES)
    )
)
# (what this test may open, every path it was refused), innermost last.
_HOME_GUARDS: list[tuple[tuple[str, ...], list[str]]] = []


def _refuse_home_opens(event: str, args: tuple) -> None:
    """The audit hook behind _no_reads_of_the_owners_home. Python raises the
    `open` event for builtins.open, io.open, os.open, and every pathlib read
    and write, so a path built by Path.home(), expanduser, or an f-string
    over HOME is refused wherever the test or the code under it opens it."""
    if event != "open" or not _HOME_GUARDS:
        return
    target = args[0]
    if target is None or isinstance(target, int):
        return
    try:
        path = os.path.realpath(os.fsdecode(target))
    except (TypeError, ValueError):
        return
    openable, refused = _HOME_GUARDS[-1]
    if _inside(path, _HOMES) and not _inside(path, openable):
        refused.append(path)
        raise HomeRead(f"a test may not open {path}, in the real home: name a file in the test's own directory")


sys.addaudithook(_refuse_home_opens)


@pytest.fixture(autouse=True)
def _no_reads_of_the_owners_home(request, tmp_path_factory):
    """No test opens a file in the real home of whoever runs the suite
    (cassini-9rx5.27).

    A fleet create reads the pool's Tailscale auth key, its Hetzner token,
    and the `.pub` beside its identity_file, and the fake provider records
    the cloud-init it renders from them. A test naming `~/...` for any of
    them would read the owner's real credentials on the owner's machine.
    This replaced a text match on two setting names, which missed
    identity_file, Path.home(), expanduser, and f-string paths: whatever
    builds the path, opening it is refused here, outside this checkout, the
    Python it runs on, and pytest's temporary directories. The refusal is
    recorded too, so a test whose code catches it still fails, at teardown.

    cassini's own cache is no exception: each test has its own
    (_own_cassini_cache), so one under the home is refused. Child
    processes are not covered: a test whose child reads a credential gives
    it a HOME of the test's own, as tests/test_fleet_cloud_init.py does.
    Same `capture`/`tui`/`network` exemption as the guards below."""
    for marker in ("capture", "tui", "network"):
        if request.node.get_closest_marker(marker):
            yield
            return
    refused: list[str] = []
    guard = ((*_OPENABLE, os.path.realpath(tmp_path_factory.getbasetemp())), refused)
    _HOME_GUARDS.append(guard)
    try:
        yield
    finally:
        _HOME_GUARDS.remove(guard)
    if refused:
        pytest.fail("opened in the real home, refused: " + ", ".join(sorted(set(refused))), pytrace=False)


@pytest.fixture(autouse=True)
def _fake_boxes_keep_their_contract():
    """Every FakeBoxes a test makes is closed at its teardown, and the test
    fails if one was sent anything but the whole slot script (cassini-2i57.8).

    tests/fleet_box.py's FakeBoxes stands in for the transport `cassini run`
    reserves its run slot over, and raises on anything else. But
    cassini/boxslots.py catches every exception its transport raises, as
    it must for a real ssh failure, and the run goes ahead unreserved: a
    broken pipe of the slot script passed every placement, routing and
    deletion-safety test (the review's TQ-05). As with the home-read guard
    above, the refusal is recorded too, and fails the test here."""
    with fleet_box.contract_kept():
        yield


@pytest.fixture(autouse=True)
def _default_docker_socket(request, monkeypatch):
    """identity.docker_socket() -> _resolve_docker_socket() is a real ssh
    probe on every call in tests -- pytest_configure() above deliberately
    disables its process-global cache (cassini-5qh: no test may see another
    test's resolved value), so anything that reaches it during the fast
    batch pays a real network round trip, once per call, every time.

    It has three separately-aliased entry points -- runtime._SOCKET_RESOLVER
    (bound to identity.docker_socket at session start), lifecycle.py's own
    `from cassini.identity import docker_socket as runtime_docker_socket`,
    and main.py's equivalent -- identity.py's own docstring names this
    exact aliasing as why patching `docker_socket` itself would miss two of
    the three callers. All three call `_resolve_docker_socket()` BY NAME
    inside identity.py's own module, though, so patching that one function
    fixes every caller at once (cassini-ufr).

    `_resolve_docker_socket()` briefly returned a `SocketProbe` (path +
    Reading) rather than a bare path (cassini-lq6m), so
    docker_socket_reading() (the confidence half runtime.ensure_context()
    used to consult before persisting a context) could tell a confirmed
    reading from a probe that could not be taken. Both were deleted once
    ensure_context() was (identity roadmap step 2, cassini-i388, followed by
    cassini-qw5p) -- stubbed here as a bare path again, which answers exactly
    as it always implicitly did for every test that never asked the reading
    question: trusted, not degraded.

    Same `capture`/`tui`/`network` exemption as the guard above. Also exempt
    tests/test_identity.py by name -- it exists specifically to test
    `_resolve_docker_socket()`'s own real behavior (its caching, its probe
    parsing) with `run_remote` mocked one layer down; overriding the function
    wholesale here would make that mocking invisible to it.
    """
    if request.node.get_closest_marker("capture") or request.node.get_closest_marker("tui"):
        yield
        return
    if request.node.get_closest_marker("network"):
        yield
        return
    if request.node.fspath.basename == "test_identity.py":
        yield
        return

    monkeypatch.setattr(identity, "_resolve_docker_socket", lambda: "/var/run/docker.sock")
    yield


@pytest.fixture(autouse=True)
def _default_active_wids(request, monkeypatch):
    """lifecycle.active_wids() calls run_remote() DIRECTLY for a `find`
    listing on the box -- a second real network-reach site the subprocess
    guard above catches (raises before any real ssh happens) but does not
    make invisible: main.reap()'s own purge_stale_data() swallows that raise
    into an on_error callback, so a test that exercises reap() without
    mocking purge_stale_data/active_wids still gets a real (blocked, not
    reached, but attempted) network call and a confusing 'purge FAILED:
    network access blocked...' line in its captured stderr that it never
    asserts about (cassini-ufr, found by cassini-84's sshspy count staying
    non-zero after the first pass -- the guard prevented the reach but this
    is what let the ATTEMPT keep happening under an unrelated test's cover).

    Same `capture`/`tui`/`network` exemption as the guards above. A test
    that wants to assert on active_wids()'s own behavior still monkeypatches
    it directly, which overrides this default."""
    if request.node.get_closest_marker("capture") or request.node.get_closest_marker("tui"):
        yield
        return
    if request.node.get_closest_marker("network"):
        yield
        return

    monkeypatch.setattr(lifecycle, "active_wids", lambda: set())
    yield


# The real purge, kept so a test can prove the default below replaced it.
REAL_PURGE_STALE_DATA = reap.purge_stale_data


@pytest.fixture(autouse=True)
def _default_no_real_purge(request, monkeypatch):
    """reap.purge_stale_data() removes images and prunes build cache
    through `docker_cli`, and in the fast batch `docker_cli` reaches THIS
    machine's own Docker daemon. With `_default_active_wids` above reporting
    no active worktrees, every `sa-*` image counts as stale, so any test that
    reached `main.reap()` without stubbing the purge removed every `sa-*`
    image on the developer's daemon, one `docker image rm` at a time
    (cassini-59al). Stubbing it per test missed one
    (test_deploy_fingerprint.py's reap test, found when a serial run of the
    fleet tests stalled for 31 minutes inside that loop), so the safe answer
    is the default here.

    Returns [] ("nothing purged"). A test that exercises the purge itself
    marks itself `real_purge` and aims the CLI where it can do no harm; `capture`,
    `tui`, and `network` tests keep the real function, as the guards above
    do."""
    for marker in ("capture", "tui", "network", "real_purge"):
        if request.node.get_closest_marker(marker):
            yield
            return
    monkeypatch.setattr(reap, "purge_stale_data", lambda *a, **kw: [])
    yield


@pytest.fixture(autouse=True)
def _default_compose_image_refs(request, monkeypatch):
    """`supervisor.run()`'s full-run branch now calls
    `state.compose_image_refs()` (cassini-unhj, identity roadmap step 4,
    change 3) UNCONDITIONALLY before running its own command -- a real
    `docker compose ... config --images` subprocess call. Every existing
    test that drives `supervisor.run()`'s full-run branch WITHOUT a fake
    `docker` on PATH (most of test_supervisor.py's own manifest/results-dir/
    log-persistence tests -- none of them are ABOUT this diagnostic, none of
    them set one up) would otherwise reach whatever real `docker` binary
    happens to be on THIS machine's PATH, exactly the accidental real-daemon
    reach this file's own module docstring rules out.

    Defaults to `()` (\"this compose file names nothing to check\"), the same
    answer the real function already gives for a workdir with no compose
    file in it -- the common case for every one of these tests' own
    `tmp_path`-based workdirs -- so this default changes no OBSERVED
    behaviour, only which of two ways it reaches "nothing to check".

    Same `capture`/`tui`/`network` exemption as the guards above. A test that
    wants to assert on this diagnostic's own behavior monkeypatches
    `state.compose_image_refs`/`images_missing_from_daemon` directly,
    which overrides this default."""
    if request.node.get_closest_marker("capture") or request.node.get_closest_marker("tui"):
        yield
        return
    if request.node.get_closest_marker("network"):
        yield
        return

    monkeypatch.setattr(state, "compose_image_refs", lambda observer, **kw: ())
    yield


@pytest.fixture(autouse=True)
def _default_verified_daemon(request, monkeypatch):
    """runtime.verified_daemon() (cassini-ockg) is a real DOUBLE round trip --
    a direct `docker system dial-stdio` subprocess call for docker_cli()'s own
    transport, plus a pin_docker_host()-pinned run_remote() `docker info` -- on
    every uncached call.
    Every write-side entry point now calls it FIRST (lifecycle.start_run(),
    ensure_image(), kill_supervisor(), reap_expired(), purge_stale_data(),
    sync.push_box_copy(), supervisor.run()), so without a default stub, every
    existing test that reaches one of those through a Python-callable fake
    `docker_cli`/`run_remote` (not a real `docker` binary on PATH) would have
    its handshake probe bypass that fake entirely -- `verified_daemon()` shells
    out to a REAL `docker` directly, never through `lifecycle.docker_cli`
    -- and either hang/fail against no daemon, or silently start describing
    THIS machine's own real Docker daemon. Neither is what those tests are
    about, and both are exactly the kind of accidental real-daemon reach
    tests/conftest.py's own docstring rules out.

    Same three-alias shape identity.docker_socket()'s own docstring names:
    `from cassini.runtime import verified_daemon` binds a SEPARATE name in
    lifecycle.py's and supervisor.py's own module namespaces, so patching
    `runtime.verified_daemon` alone would miss both -- all three are patched
    here, mirroring how `lifecycle.docker_cli` (imported the same way) is
    patched at each call site rather than at its origin.

    Same `capture`/`tui`/`network` exemption as the guards above, plus
    tests/test_verified_daemon.py by name -- it exists specifically to
    exercise the real handshake logic end to end.
    """
    if request.node.get_closest_marker("capture") or request.node.get_closest_marker("tui"):
        yield
        return
    if request.node.get_closest_marker("network"):
        yield
        return
    if request.node.fspath.basename == "test_verified_daemon.py":
        yield
        return

    stub = lambda: runtime.VerifiedDaemon(name=REPLAY_STUB_DAEMON_NAME, rootless=True, endpoint="stub")  # noqa: E731
    monkeypatch.setattr(runtime, "verified_daemon", stub)
    monkeypatch.setattr(lifecycle, "verified_daemon", stub)
    monkeypatch.setattr(supervisor, "verified_daemon", stub)
    yield


@pytest.fixture
def results_tree(tmp_path):
    """Build a `test-results/` tree from {dirname: mtime_offset_seconds}.

    Returns the root that `latest_stamp_dir()` should be pointed at. The mtime
    offsets exist so a test can make the *wrong* answer look newest on disk —
    that is the whole point of the function under test.
    """

    def _build(dirs: dict[str, int]) -> str:
        tr = tmp_path / "test-results"
        tr.mkdir()
        for name, offset in dirs.items():
            d = tr / name
            d.mkdir()
            import os

            os.utime(d, (1_700_000_000 + offset, 1_700_000_000 + offset))
        return str(tmp_path)

    return _build
