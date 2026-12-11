"""Host operations and private SSH/local shell transport.

Daemon capabilities own Docker commands in daemon.py. This module owns fixed
host operations and their transport, plus the endpoint verification shared by
both forms of Docker access. Consumers supply data to named operations, never
shell text. Rsync file transport belongs to sync.py.
"""

from __future__ import annotations

import ast
import json
import math
import os
import shlex
import signal
import socket
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cassini import slots

# Re-exported so a caller that must catch a bounded daemon call's timeout
# (cassini-afyh) never needs its own `import subprocess` — tests/test_import_
# boundaries.py restricts that import to this module (and sync.py/repo.py/
# supervisor.py, none of which apply here) precisely so process execution
# stays owned in one place.
TimeoutExpired = subprocess.TimeoutExpired
# Same reasoning, cassini-ld28: a caller that types the RESULT a daemon.Mutator/
# _run_remote() call hands back (e.g. a `build()` callback passed to a shared
# decision function) needs the type, not a second import of the module that
# owns process execution.
CompletedProcess = subprocess.CompletedProcess


def interrupt_preparation() -> None:
    """Ask this worker's own main thread to leave through normal cleanup."""
    signal.raise_signal(signal.SIGINT)


PREPARATION_FD_ENV = "_CASSINI_PREPARATION_FD"
PREPARATION_WID_ENV = "_CASSINI_PREPARATION_WID"
PREPARATION_ID_ENV = "_CASSINI_PREPARATION_ID"


_PREPARATION_SCRIPT = f"""import os
from cassini.fleet import launching
wid = os.environ[{PREPARATION_WID_ENV!r}]
run_id = os.environ[{PREPARATION_ID_ENV!r}]
try:
    from cassini.main import app
    app()
except BaseException as exc:
    launching.worker_exited(wid, run_id, exc)
    raise
else:
    launching.worker_exited(wid, run_id, None)
"""


@dataclass(frozen=True)
class PreparationRequest:
    """One fixed full-run preparation; repository arguments are literal data.

    This cannot select an executable, Python source, environment mapping or
    Cassini subcommand. The worker always enters the same installed run path.
    """

    wid: str
    run_id: str
    run_arguments: tuple[str, ...]
    fleet_wait_s: float

    def __post_init__(self) -> None:
        if any(not isinstance(value, str) or not value or "\0" in value for value in (self.wid, self.run_id)):
            raise ValueError("preparation needs a worktree and run identity without NUL")
        if type(self.run_arguments) is not tuple or any(
            not isinstance(value, str) or "\0" in value for value in self.run_arguments
        ):
            raise TypeError("preparation run arguments must be a tuple of literal strings without NUL")
        if (
            type(self.fleet_wait_s) not in (int, float)
            or not math.isfinite(self.fleet_wait_s)
            or self.fleet_wait_s < 0
            or not float(self.fleet_wait_s).is_integer()
        ):
            raise ValueError("preparation fleet wait must be a whole nonnegative number of seconds")


def start_preparation(request: PreparationRequest, *, lock_fd: int, log_path: str) -> int:
    """Start the fixed Cassini preparation worker, inheriting its kernel lock.

    The interpreter, worker source, run command and identity marker names are
    owned here. Callers supply only a validated request and lock/log data.
    Environment values are copied from this invocation; no caller can supply
    an alternate process environment or executable through this operation.
    The child owns a new session and writes to its run's private log, while
    pass_fds transfers the same open-file description without an ownership gap.
    """
    if type(request) is not PreparationRequest:
        raise TypeError("preparation requires a PreparationRequest, not executable argv")
    argv = [
        sys.executable,
        "-c",
        _PREPARATION_SCRIPT,
        "run",
        "--fleet-wait",
        str(int(request.fleet_wait_s)),
        *request.run_arguments,
    ]
    env = dict(os.environ)
    env.update(
        {
            PREPARATION_FD_ENV: str(lock_fd),
            PREPARATION_WID_ENV: request.wid,
            PREPARATION_ID_ENV: request.run_id,
        }
    )
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    fd = os.open(log_path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "a") as log:
        child = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
            pass_fds=(lock_fd,),
            start_new_session=True,
        )
    return child.pid


BOX_HOSTNAME = "example"  # the PHYSICAL host (post Aug 2026 rename)
WORKLOAD_HOSTNAME = "cassini-vm"  # the KVM guest that actually runs test workloads

# The override, and what it overrides, named once so `host()` and
# `host_source()` cannot answer from two different literals — the whole point
# of host_source() is that it describes what host() ACTUALLY just did.
HOST_ENV = "REMOTE_TEST_HOST"
DEFAULT_HOST = "worker-vm"
# Beside REMOTE_TEST_HOST whenever cassini, not the caller, chose the host for
# this process: "<ssh alias> <origin>". main._pin_host writes the two
# together; chosen_host() reads them.
HOST_ORIGIN_ENV = "CASSINI_HOST_ORIGIN"


def is_on_box() -> bool:
    """True when this process is running on the PHYSICAL host, `example`.

    Its one consumer was the su-to-claudeuser elevation, which is gone — that
    user does not exist on this box and the rootless daemon removed the reason to
    elevate at all. It is NOT the question "are the daemon/tree/results local" —
    see `on_workload_host()`.

    Override with CASSINI_LOCAL=0/1 for testing.
    """
    forced = os.environ.get("CASSINI_LOCAL")
    if forced is not None:
        return forced == "1"
    return socket.gethostname().split(".")[0] == BOX_HOSTNAME


def on_workload_host() -> bool:
    """True when the docker daemon, the mirrored tree and the results are LOCAL.

    Until the KVM rebuild this was the same question as `is_on_box()`, because
    workloads ran on the physical host. They no longer do: heavy pytest/xdist
    load panicked that host's kernel three times in one night, so workloads
    moved into `cassini-vm`, a guest with its own kernel. A guest panic stays
    inside the guest — that boundary is the entire point of the exercise.

    Which means the physical host is now just another CLIENT, exactly like the
    Mac. Answering this with `is_on_box()` sends a box-native session's test
    load back onto the bare metal, silently, via a code path that looks correct
    and WAS correct until the rebuild. `salesagent-remote-run` is the acute
    case: it dispatches the full heavy suite, the precise workload the VM was
    built to contain.

    Override with CASSINI_LOCAL=0/1 for testing.
    """
    forced = os.environ.get("CASSINI_LOCAL")
    if forced is not None:
        return forced == "1"
    return socket.gethostname().split(".")[0] == WORKLOAD_HOSTNAME


def host() -> str:
    """The target that runs test workloads. NOT the physical box.

    Points at worker-vm (Aug 2026): a KVM guest, not the bare-metal box.
    Test workloads crashed the physical host's kernel three times in one
    night (ENTRY_TRAMPOLINE stack guard hits, a segment GPF — genuine
    kernel-internal faults under heavy xdist load, not something any
    container-level setting can contain, since containers share the host
    kernel by design). This is now a real privilege/crash boundary, not
    just credential separation: a guest kernel panic stays inside the VM.
    Reachable via ProxyJump through `controller-host` (see ~/.ssh/config) — no
    code here needs to know it's a multi-hop connection.

    This is the ONE definition now. `bin/sa-top` and `bin/salesagent-remote-run`
    no longer carry their own hardcoded defaults — both resolve the host by
    calling `cassini` (`sa-top` execs `cassini top`; `salesagent-remote-run`
    reads `HOST="$(cassini host)"`), collapsing what
    the KVM rebuild found as three independently hardcoded,
    mutually INCONSISTENT copies (controller-host / controller-host-cassini / controller-host) down
    to this one.
    """
    return os.environ.get(HOST_ENV, DEFAULT_HOST)


def chosen_host() -> tuple[str, str] | None:
    """The ssh alias cassini chose for this process, and who chose it, while
    REMOTE_TEST_HOST still holds that alias; None when the host is the
    caller's own, or the default (cassini-9rx5.12, cassini-2i57.35).

    cassini chooses a host by placing a full run, or, for a command about a
    run, by reading where that run launched (main._pin_host). Read per call,
    as `host()` is.
    """
    pinned = os.environ.get(HOST_ENV)
    alias, _, origin = os.environ.get(HOST_ORIGIN_ENV, "").partition(" ")
    if pinned is None or alias != pinned or not origin:
        return None
    return alias, origin


def callers_host() -> str:
    """The host this process's caller addressed: REMOTE_TEST_HOST as the
    caller set it, or the default. `host()` until cassini chooses another
    machine for the process (chosen_host()); then the default, because
    cassini chooses only for a process whose caller set no REMOTE_TEST_HOST.
    Placement and the launch record both stand aside for it, and they are
    the only two that pin (tests/test_guards_the_host_is_written_in_one_place.py,
    PIN_CALLERS)."""
    return DEFAULT_HOST if chosen_host() is not None else host()


def on_host(alias: str) -> bool:
    """True when this process runs on the machine `alias` names (cassini-2i57.35).

    That is the workload host (`on_workload_host()`), addressed as the
    caller addressed it (`callers_host()`). A host cassini chose for the
    process is the machine placement or a launch record named, so it is
    another machine, even though `host()` now names it. Asking `host()`
    here instead sent a reservation's hand-back, after placement pinned the
    placed machine, to a local `bash -c` on the workload host's own box.
    """
    return on_workload_host() and alias == callers_host()


def env_source(env: str) -> str:
    """WHERE a value read from `env` came from: the variable's NAME, or "default".

    The generic half of cassini-dche's `host_source()`, extracted so a SECOND
    overridable addressing fact costs a parameter rather than a parallel
    implementation (cassini-sh0c: `REMOTE_TEST_BASE` had the identical
    no-provenance shape `REMOTE_TEST_HOST` had before dche, and the instruction
    was explicitly to reuse this mechanism, not to invent a sibling).

    Read from `os.environ` per call, never cached, never captured at import --
    the rule `host_source()` states for itself below and for the same reason: a
    provenance that could go stale against the value it describes would be a
    confident wrong answer, which is worse than none.

    Membership, not truthiness: `REMOTE_TEST_BASE=` (empty) is "you set it, to
    nothing", not "default", which would name an origin the value did not have.
    """
    return env if env in os.environ else "default"


def provenance_phrase(resolved: str, env: str) -> str:
    """A value and WHERE it came from, in one phrase.

        '/srv/other-runs' (from REMOTE_TEST_BASE)
        '/srv/sa-runs' (default — REMOTE_TEST_BASE unset)

    The generic half of `host_phrase()` below, which is now a call to this with
    `HOST_ENV` -- so the two overridable addressing facts cassini has cannot
    describe their origins in two different vocabularies. The wording is
    unchanged from what dche shipped, and pinned as such
    (tests/test_a_run_names_the_host_and_tree_it_used.py::
    TestTheHostPhrasesExactWordingIsUnchangedByTheGeneralisation) precisely
    because four existing surfaces already render it.

    `resolved` is passed IN rather than re-derived here, for the reason
    `host_phrase()` documents: a caller's own name for the value is what the
    address line beside it interpolates, and a phrase that resolved the value
    independently could describe something the caller is not printing.
    """
    source = env_source(env)
    origin = f"default — {env} unset" if source == "default" else f"from {source}"
    return f"'{resolved}' ({origin})"


def host_source() -> str:
    """WHERE `host()`'s answer just came from: `HOST_ENV`, or `"default"`.

    An unset override is indistinguishable from an honoured one — that is the
    whole of cassini-dche's surviving, cassini-side defect. An agent typed
    `REMOTE_TEST_HOST=worker-a-vm cassini test unit`, its env never reached the
    process, and what came back said `on 'worker-vm'`: a true sentence about
    a box nobody asked for, indistinguishable from the same sentence after a
    deliberate choice. "Honoured, or it fails loudly saying it cannot be"
    (the bead's own DONE clause) can only honestly mean STATE WHICH, because
    nothing inside a process can tell "you meant not to set it" from "you
    meant to and it was lost".

    Read from `os.environ` per call, exactly like `host()` — never cached,
    never captured at import. A provenance that could go stale against the
    value it describes would be worse than none: it would be a confident,
    wrong answer to the question this exists to answer.

    Membership, not truthiness: `REMOTE_TEST_HOST=` (empty) makes `host()`
    return "", and the honest report of that is "you set it, to nothing" —
    not "default", which would name a box `host()` is not returning.

    Kept as its own NAME over the generic `env_source()` (cassini-sh0c), rather
    than replaced by it: `cassini stats` and `cassini top` both put
    `host_source()` into their JSON payloads, and this is the one function that
    knows WHICH variable `host()` actually reads.
    """
    return env_source(HOST_ENV)


def host_phrase(resolved: str | None = None) -> str:
    """The box, and WHERE that box came from, in one phrase (cassini-dche).

        'worker-a-vm' (from REMOTE_TEST_HOST)
        'worker-vm' (default — REMOTE_TEST_HOST unset)

    When the wrong thing gets run, "where did this come from" is the first
    question, and re-deriving it by hand is a poor answer. An agent that typed
    the override and reads `unset` learns in one line that its environment
    never reached this process — the reported incident, which was otherwise
    invisible because a defaulted host and a requested one printed identically.

    `resolved` exists so a caller can pass the host through ITS OWN name for
    it. main.py does: every line in its banners interpolates main's `host`, so
    a provenance line that resolved the value independently could name a
    different machine than the address printed beside it. Callers with no such
    adjacent line (cassini stats' host line) omit it and get `host()`.

    Lives HERE rather than in main.py, where cassini-dche first wrote it,
    because main.py is the top of the import graph (tests/test_import_
    boundaries.py) and cassini stats/top sit below it. That is precisely why
    they went on reporting cores, load and disk for an unnamed machine long
    after every other surface named it — the phrasing they needed was in the
    one module they may not import (cassini-ns3d). The FACT is `host_source()`
    just above; this is only its rendering.

    The rendering itself is `provenance_phrase()` (cassini-sh0c), shared with
    `REMOTE_TEST_BASE`'s own provenance. What stays here is WHICH variable and
    WHICH default -- the same split `host_source()`/`env_source()` has.
    """
    return provenance_phrase(host() if resolved is None else resolved, HOST_ENV)


def _deliberate_daemon_override() -> str | None:
    """The ambient `DOCKER_HOST` when it counts as an address a human/caller
    set ON PURPOSE, wherever this process happens to be running — the
    cassini-3g8 provenance rule, factored out of `docker_env()`'s off-box
    branch and `remote_docker_host()` so the two (and, since cassini-4ly5,
    `verified_daemon()`'s `_daemon_identity_key()` /
    `_cli_transport_is_pinned_to_host()`) apply the identical test rather
    than copies that could drift.

    Named `_deliberate_daemon_override`, not `..._off_box_...`, since
    cassini-4ly5's second regression: the identical override can happen ON
    the workload host too (`CASSINI_LOCAL=1` plus an explicit `DOCKER_HOST`,
    e.g. this suite's own dind-backed TUI tests) — `docker_env()`'s on-box
    branch already honours that (see its own comment, "a developer with
    CASSINI_LOCAL=1 pointing at an explicit daemon"), so a helper that only
    ever answered for off-box left every on-box caller of it blind to the
    exact same fact.

    None when there is nothing to honour:
      - unset — docker's own compiled-in default (or, on-box, the resolved
        socket) is what "no override" means everywhere.
      - `unix://`/`fd://` — a local socket address is always THIS box's own
        daemon, off-box or on, never a deliberate pointer AWAY from it
        (docker_env()'s off-box crash-boundary comment has the incident this
        guards for the off-box case; on-box it is exactly the shape
        lifecycle.launch's own `-e DOCKER_HOST=unix://{sock}` uses to name
        the rootless supervisor socket, still this box's own daemon).
      - `ssh://`, but ONLY `on_workload_host()` — docker_env()'s on-box
        branch drops an `ssh://`-shaped ambient value as inherited noise (the
        one shape that can only have arrived by inheriting the hop the Mac or
        physical host set to reach the box in the first place, never
        something typed on the box on purpose) rather than honouring it the
        way it does every other shape. Off-box, the identical `ssh://` value
        IS honoured (it may name a DIFFERENT box entirely), so this exception
        applies only when already on the workload host. It asks where this
        PROCESS is (`on_workload_host()`), not whether `host()` is this
        machine (`on_host()`): the value was inherited here whatever machine
        cassini pinned since, and honouring it once placement pinned another
        one would aim that run's launch at the inherited hop instead of the
        placed machine (cassini-2i57.43).
    """
    ambient = os.environ.get("DOCKER_HOST", "")
    if not ambient or ambient.startswith("unix://") or ambient.startswith("fd://"):
        return None
    if on_workload_host() and ambient.startswith("ssh://"):
        return None
    return ambient


def remote_docker_host() -> str | None:
    """The DOCKER_HOST a shell ON THE BOX must use to reach the same daemon
    `daemon.py`'s CLI transport addresses, or None when docker's own default is correct.

    Off-box, `docker_env()` now sets DOCKER_HOST directly to the ssh://
    endpoint it derives (identity roadmap step 2, cassini-i388) rather than a
    context name — but that endpoint is a CLIENT-side fact (it says how to
    reach the box FROM HERE) and means nothing to a shell already running ON
    the box, which the ssh hop would send straight back out over the network
    to the machine it is already on. What the box needs instead is the plain
    socket: `unix://{socket}`, or docker's own default when that IS the
    ordinary rootful path. That translation — ssh:// (client-side) to
    unix:///nothing (box-side) — is the only thing this function still adds.

    The cassini-3g8 provenance rule is applied a SECOND time below, on
    purpose, not read off docker_env()'s return value the way this used to.
    Before this step, docker_env()'s off-box branch set DOCKER_HOST only when
    a caller had deliberately named one (the context route left DOCKER_HOST
    unset entirely), so `docker_env().get("DOCKER_HOST")` alone told the two
    cases apart. Now docker_env() ALWAYS sets DOCKER_HOST off-box — a
    deliberate value, honoured verbatim, or the ssh:// address this module
    itself derives for the very reason `context_name()` used to exist — and
    the two are string-identical in SHAPE, so the returned value alone can no
    longer answer "did a human ask for this". Re-examining the ambient
    environment variable directly, with the exact same test docker_env()'s
    off-box branch applies to it, is what keeps the two from silently
    drifting apart again — the two-language split cassini-atty's first fix
    had to bridge.

    "On the box" is `on_host(host())`, _run_remote()'s own question for a
    command with no host named, since the shell this address is for is the
    one _run_remote() starts (cassini-2i57.43). On the workload host after
    placement pinned another machine, that shell runs on the placed machine
    over ssh and needs its plain socket, never docker_env()'s ssh:// address
    for it, which would send the box's docker calls out over ssh to the box
    itself.
    """
    if on_host(host()):
        # docker_env()'s on-box branch is untouched by this step: it still
        # pops DOCKER_HOST only when it is an inherited ssh:// hop, so its
        # returned value is still an unambiguous "the caller meant this"
        # signal here — safe to read off docker_env() rather than re-derive.
        return docker_env().get("DOCKER_HOST")
    override = _deliberate_daemon_override()
    if override is not None:
        # The same caller-stated address docker_env()'s off-box branch just
        # honoured verbatim for daemon.py's CLI transport — honour it here too, so both
        # transports agree on what "deliberate" meant.
        return override
    sock = _SOCKET_RESOLVER() if _SOCKET_RESOLVER is not None else "/var/run/docker.sock"
    return f"unix://{sock}"


def pin_docker_host(cmd: str) -> str:
    """`cmd`, made to reach the daemon remote_docker_host() names.

    `export VAR=…; cmd` and NOT the `VAR=… cmd` prefix form. A prefix assignment
    binds to the FIRST command in a chain only, and the one command this exists
    for is `cd {dest} && … docker compose build` — so the prefix form is a no-op
    at the exact site cassini-atty was reported from, while still putting the
    socket in the command string where a substring check would find it. Measured:
    `sh -c 'VAR=p cd /tmp && echo "$VAR"'` prints nothing.

    `unset` rather than nothing when there is no address to name: on the box this
    is a local `bash -c` that INHERITS the real environment, so an inherited
    ssh:// hop — the one value docker_env() says must never reach the box's own
    docker calls — would otherwise survive on this transport while being dropped
    on the other. Clearing it mirrors docker_env()'s two outcomes exactly.
    """
    pin = remote_docker_host()
    if pin is None:
        return f"unset DOCKER_HOST; {cmd}"
    return f"export DOCKER_HOST={shlex.quote(pin)}; {cmd}"


# How long ssh may take to reach a box before _run_remote() reports that it did
# not answer (cassini-074f). ConnectTimeout bounds the TCP connect and the wait
# for the server's banner, which behind a ProxyJump arrives through the jump,
# and the hello to a ControlMaster. Measured with OpenSSH 10.0 and
# ConnectTimeout=3 (2026-11-24): a proxy whose far end never speaks ended at
# 3.0 s, and a control socket that accepts and never answers ended at 3.0 s.
# It bounds nothing after the session opens, so a call that must also end
# passes its own overall timeout. The value is the handshake's
# budget (_HANDSHAKE_TIMEOUT_S, below): every command that touches the daemon
# needs its first whole round trip inside that, so a longer connect could never
# be used, and a shorter one would refuse a slow link the handshake accepts. A
# cold connect through the owner's ProxyJump, no master on either hop, took
# 0.9-1.4 s (2026-11-24).
SSH_CONNECT_TIMEOUT_S = 10
# BatchMode=yes: nothing _run_remote() starts can answer a prompt, so a
# passphrase or host-key prompt fails at once instead of waiting forever. It
# changes nothing for a ControlMaster already up: the multiplexed session asks
# for nothing (tests/test_a_host_that_never_answers_is_named_within_a_bound.py).
_SSH_BOUNDS = ("-o", f"ConnectTimeout={SSH_CONNECT_TIMEOUT_S}", "-o", "BatchMode=yes")


def _run_remote(
    cmd: str,
    *,
    stream: bool = False,
    check: bool = True,
    text: bool = True,
    input: bytes | str | None = None,  # noqa: A002 — mirrors subprocess.run's own kwarg
    pin_docker: bool = True,
    timeout: float | None = None,
    host: str | None = None,
) -> subprocess.CompletedProcess:
    """Internal shell transport for fixed host operations and daemon capabilities.

    Callers outside runtime.py and daemon.py cannot name this entry point
    (TID251). Host operations build fixed commands here from quoted data;
    daemon.py alone assembles Docker scripts. There is no public shell alias.

    Every SSH has a noninteractive connect bound. The operation chooses its
    whole-call timeout; streaming builds and copies retain no overall cap.
    Pinned operations verify the invocation's endpoint before executing and
    export that exact daemon address. The handshake's own second transport
    uses the existing reentrancy guard. Socket discovery, slots, preflight
    and controller readers do not need a daemon and explicitly omit the pin.

    An explicitly named host is local only when on_host(target) says so.
    Named-host Docker operations are confined to daemon.Builder, which owns
    the fleet's fresh builder rootless context. They cannot use the invocation
    daemon's pin, whose address is derived from the invocation host.
    """
    if host is not None and pin_docker:
        raise ValueError(
            f"_run_remote(host={host!r}) with pin_docker=True: the daemon address is derived for "
            f"{_machine(None)!r}, this process's own host, not per host; pass pin_docker=False for a "
            "command that runs no docker"
        )
    if pin_docker:
        if not handshake():
            verified_daemon()
        cmd = pin_docker_host(cmd)
    target = _machine(host)
    if target.startswith("-"):
        raise ValueError("a host must name a machine, not an SSH option")
    local = on_host(target)
    full = ["bash", "-c", cmd] if local else ["ssh", *_SSH_BOUNDS, target, cmd]
    if stream:
        return subprocess.run(full, check=check, input=input, timeout=timeout)
    return subprocess.run(full, capture_output=True, text=text, check=check, input=input, timeout=timeout)


def _machine(named: str | None) -> str:
    """The machine `_run_remote()` addresses: `named`, or `host()` when the
    caller named none. Outside `_run_remote()` because its `host` parameter
    shadows `host()` there."""
    return host() if named is None else named


def read_box_file(path: str, *, expand_tilde: bool) -> str | None:
    """Read one small file OUT OF the box, over one `_run_remote()` round trip.

    cassini-v662 (identity roadmap step 7a / AR-02): the single implementation
    of "read a small file off the box, tolerating absence" that
    `sync._read_box_file` and `lifecycle._box_run_launch_lock`'s owner-stamp
    read used to each re-derive locally, with two different quoting policies.
    `expand_tilde` makes that policy an explicit per-call parameter instead of
    an implicit one:

    - `expand_tilde=True` expands only a leading `~/` (or `~`) through the
      remote login's quoted `$HOME`. The remaining path is shell-quoted as
      literal data, including spaces, substitutions and metacharacters.
    - `expand_tilde=False` runs `path` through `shlex.quote()` first, for
      callers whose `path` is already a concrete, already-expanded absolute
      path with no `~` to expand (e.g. a lock directory's owner-stamp file).

    Returns `None` — never raises — for "the file does not exist", "the file
    is empty", or "the remote command's own exit was non-zero"; those three
    are indistinguishable from here and all mean the same thing to a caller:
    unknown, don't trust it. A TRANSPORT-level exception (ssh itself failing
    to run, a decode error) is deliberately NOT swallowed here — it propagates
    out of `_run_remote()` exactly as any other caller of that function would
    see it. Callers that want "any failure at all" folded into `None` (as
    `sync._read_box_file`'s own historical contract did) wrap this call in
    their own `except Exception`; callers that need a broken transport to
    surface loudly (the run-launch lock) get that by NOT wrapping it.
    """
    quoted = _box_path(path, expand_tilde=expand_tilde)
    done = _run_remote(f"cat {quoted} 2>/dev/null", check=False)
    if done.returncode != 0:
        return None
    content = done.stdout.strip()
    return content or None


def write_box_file(path: str, content: str, *, expand_tilde: bool) -> None:
    """Stamp `content` INTO a small file on the box, over one round trip.

    The write half of `read_box_file()`'s consolidation (cassini-v662). Same
    `expand_tilde` policy: `True` expands only the leading home marker and
    quotes the rest of the path; `False` quotes the whole path. `content` is always
    `shlex.quote()`-d regardless — it is data being written, never a path
    that needs shell expansion, so quoting it is always safe and always free.

    Does NOT itself suppress exceptions or check the outcome — some existing
    callers (`sync._write_box_file`) are deliberately best-effort and wrap
    this in their own `contextlib.suppress(Exception)`; others may want a
    failed write to surface. That policy belongs to the caller, not here.
    """
    quoted = _box_path(path, expand_tilde=expand_tilde)
    _run_remote(f"printf '%s' {shlex.quote(content)} > {quoted}", check=False)


def scp_bytes(data: bytes, remote_path: str) -> None:
    """Write an arbitrary BYTES payload to `remote_path` on the box.

    Relocated from `sync.py` (cassini-v662, AR-02) — `sync.scp_bytes` is now a
    thin wrapper delegating here. Deliberately NOT merged into
    `write_box_file()`: that primitive embeds its (string) content directly in
    the command line via `shlex.quote()`, which is wrong for an arbitrary,
    possibly large, possibly binary payload — this instead pipes `data` over
    stdin (`stream=True`) to a `cat` redirect, and creates the destination
    directory first, neither of which `write_box_file()`'s callers need.
    """
    cmd = f"mkdir -p {shlex.quote(os.path.dirname(remote_path))} && cat > {shlex.quote(remote_path)}"
    _run_remote(cmd, input=data, stream=True)


def read_remote(remote_path: str) -> bytes:
    """Read `remote_path` off the box, as raw BYTES.

    Relocated from `sync.py` (cassini-v662, AR-02) — `sync.read_remote` is now
    a thin wrapper delegating here. Deliberately NOT merged into
    `read_box_file()`: that primitive returns `str | None` (`None` standing in
    for "absent"), decoded and stripped; this returns raw `bytes`, always,
    even when the file is absent (`b""`, via the command's own `|| true`) —
    a caller reading a binary manifest needs the exact bytes, not a text
    contract with an absence sentinel.
    """
    cmd = f"cat {shlex.quote(remote_path)} 2>/dev/null || true"
    return _run_remote(cmd, check=False, text=False).stdout


_SOCKET_RESOLVER: Callable[[], str] | None = None


@dataclass(frozen=True)
class _SocketResolver:
    resolve: Callable[[], str]
    failure: Callable[[], str | None] | None

    def __call__(self) -> str:
        return self.resolve()


def set_socket_resolver(resolver: Callable[[], str], *, failure: Callable[[], str | None] | None = None) -> None:
    """Register WHO answers "which docker socket", without importing them.

    identity.py owns that question (identity.docker_socket()) but cannot be
    imported here — it already imports its socket probe FROM this module, and the
    reverse would be a cycle (tests/test_import_boundaries.py's cycle check
    enforces this; tried the direct import first, it failed loudly and
    correctly). And a LITERAL re-derivation here would trip the sibling guard
    that exists for exactly this reason — "only identity.py may ask the
    machine who it is" (tried that too, tests/test_import_boundaries.py
    ::test_only_identity_derives_the_test_uid caught the duplicated `id -u`
    probe by pattern, which is the guard doing its job).

    So the caller that already imports both — main.py, the top of the import
    graph, nothing imports it back — registers identity.docker_socket() here
    ONCE. Storing a reference costs nothing; the registered function is not
    CALLED until `_box_docker_endpoint()` actually needs an endpoint, which
    preserves this module's own laziness (no ssh probe for a subcommand,
    like `cassini prime`, that never touches docker).

    Every one of cassini's own docker argv calls goes through `daemon.Observer`
    or `daemon.Mutator`, which all funnel through `docker_env()` and this ONE resolver — reaper
    queries, `top`, `status`, and the call that launches the supervisor in
    the first place all agree on one daemon by construction, not by every
    call site remembering to ask the same question (cassini-qay.24.3, found
    live: half the ownership picture pointed at rootful while the stack it
    orchestrated ran rootless on the other daemon, and neither half could see
    what the other created).

    The optional failure callback reports why socket discovery fell back,
    without issuing another probe. Handshake refusals include that context:
    reaching a rootful daemon after a failed socket probe does not establish
    that the intended daemon is rootful.
    """
    global _SOCKET_RESOLVER
    _SOCKET_RESOLVER = _SocketResolver(resolver, failure)


def _box_docker_endpoint() -> str:
    """`ssh://{host}` for a rootful daemon, `ssh://{host}/path/to/socket` for
    rootless — the SAME fact identity.docker_socket() already resolves, via
    the registered resolver (see set_socket_resolver()) so this module never
    has to ask the machine directly.

    No resolver registered (tests, or a caller that never wired one up) ->
    the plain rootful-shaped default, unchanged from before rootless existed.
    """
    sock = _SOCKET_RESOLVER() if _SOCKET_RESOLVER is not None else "/var/run/docker.sock"
    return f"ssh://{host()}{sock}" if sock and sock != "/var/run/docker.sock" else f"ssh://{host()}"


def docker_env() -> dict[str, str]:
    # The daemon of the machine host() names, local only when this process is
    # on it (`on_host()`, cassini-2i57.43). On the workload host after
    # placement pinned another machine, the daemon is that machine's: the
    # branch below the local one derives its ssh:// address, as from the Mac.
    if on_host(host()):
        # Inside the VM the daemon IS local — no ssh:// hop to itself. So the
        # ambient value is never an inherited hop address, and dropping it is
        # the right default: with nothing declared, docker's own compiled-in
        # default is what "local" means.
        #
        # But "local" and /var/run/docker.sock stopped being the same fact when
        # the daemon went rootless (cassini-dh6). A rootless daemon listens on
        # /run/user/<uid>/docker.sock, and the supervisor is launched with
        # `-e DOCKER_HOST=unix://{sock}` naming it (lifecycle.launch) precisely
        # because the compiled-in default is not there. Popping it unconditionally
        # sent every daemon.py call inside the supervisor back to a socket that
        # does not exist — "Cannot connect to the Docker daemon at
        # unix:///var/run/docker.sock", every slice, plus a silently failing
        # `docker image inspect` that rebuilt the test image every time.
        #
        # The SCHEME is enough to tell the two apart, and the test is PROVENANCE:
        # ssh:// is the only value that can arrive here by inheritance, because
        # it is what the Mac sets to reach this box. Everything else was typed by
        # someone who meant it — the supervisor's own launch naming a rootless
        # socket, or a developer with CASSINI_LOCAL=1 pointing at an explicit
        # daemon — so everything else is kept.
        #
        # This used to be an ALLOW list of unix:// and fd:// rather than a DENY
        # list of ssh://, which is not what the paragraph above describes and not
        # what it means. tcp:// fell through the gap, and since _run_remote() is a
        # plain `bash -c` here that DOES inherit the ambient address, the two
        # transports in one process then resolved to different daemons: measured
        # live as one `cassini stats` panel showing 20 runs from the tcp:// daemon
        # beside a cache table from the local socket, rendered as one box
        # (cassini-3g8). Same failure shape as cassini-qay.24.3, one layer up.
        env = dict(os.environ)
        if env.get("DOCKER_HOST", "").startswith("ssh://"):
            env.pop("DOCKER_HOST", None)
        return env
    # From the Mac AND from the physical host alike: the daemon is in the VM.
    # And from the workload host, when cassini pinned another machine.
    #
    # A deliberately set DOCKER_HOST is HONOURED, with one exception. The code
    # substituted its own address unconditionally, which is the behaviour the
    # test below calls "the destructive half" — and that test passed anyway,
    # because it only asserted the variable was set at all. Someone pointing
    # cassini at another box was silently redirected here.
    #
    # The exception is the crash boundary and it is not negotiable: a LOCAL
    # SOCKET while off-box would run test containers on the physical host's own
    # daemon, beside vikunja and authelia, on the kernel that kept panicking
    # (cassini-03k.12). That is the one address which cannot be what the caller
    # meant, so it is the one that gets overridden.
    if _deliberate_daemon_override() is not None:
        return dict(os.environ)

    # DOCKER_HOST set directly to the ssh:// endpoint `_box_docker_endpoint()`
    # already computes, not a persistent named context (identity roadmap step
    # 2, cassini-i388). Docker's ssh transport, ProxyJump handling and
    # ControlMaster reuse are IDENTICAL for DOCKER_HOST=ssh:// and a context
    # pointing at the same address (cassini-03k.40 established the two
    # byte-identical before the context migration ever landed) — the context
    # only ever added a persistent NAME on disk, and that persistence is
    # exactly the substrate that rotted across an entire family of incidents:
    # a meta.json to half-delete (cassini-7o09), a create/update returncode to
    # mishandle (cassini-q3m9), a persisted wrong-shape endpoint sitting
    # invisible (cassini-lq6m), a leaked cassini-<host> context/builder row on
    # the box (cassini-79hj). None of that state exists to rot anymore — a
    # failed derivation degrades for ONE process and evaporates; it is never
    # written to disk, so there is nothing left for another process to
    # corrupt, half-delete, or leak.
    env = dict(os.environ)
    env["DOCKER_HOST"] = _box_docker_endpoint()
    return env


class DaemonRefused(RuntimeError):
    """Raised when `verified_daemon()` cannot confirm ONE rootless daemon
    answers on both transports. Refuses to act, never a degrade-and-continue.

    Distinct from `tests/capture.py`'s class of the same name — that one
    guards a TEST recorder against touching a production box; this one guards
    a write-side PRODUCTION operation (launch/build/kill/reap/sync-that-
    deletes) against acting on an unverified or ambiguous daemon. Same
    reasoning (cassini-ockg ports the primitive, not the class): an Exception,
    never a skip or a silently-degraded default, because a skip is exactly
    how this family of bug kept "passing" while the wrong daemon ran the
    work.
    """


@dataclass(frozen=True)
class VerifiedDaemon:
    """What `verified_daemon()` confirmed: not an address cassini computed,
    but what the daemon that actually answered said about itself, on BOTH
    transports, in agreement."""

    name: str
    rootless: bool
    endpoint: str


# `docker info --format` template for the ONE round trip the pinned
# `_run_remote()` transport needs: the daemon's self-reported name (`docker
# context create`'s NAME is a client-side label; `.Name` here is the DAEMON's
# own, which is the fact this handshake exists to compare) and its
# SecurityOptions, whose `name=rootless` member is ogvi's owner decision made
# checkable — rootful is a different machine, not a degraded mode of this one.
_DAEMON_INFO_FORMAT = "{{.Name}}|{{json .SecurityOptions}}"

# The same two facts for `daemon.py`'s CLI transport, asked of the daemon
# directly: the raw API request `docker info` itself ends in, written to
# `docker system dial-stdio` — the built-in every `ssh://` connection already
# runs on the far side, so no new dependency. NOT `docker info` (cassini-nwan):
# that command first runs `<plugin> docker-cli-plugin-metadata` for every CLI
# plugin installed on THIS machine, with no timeout, so its latency is bounded
# by the slowest local plugin rather than by the daemon. Measured live with
# Docker Desktop wedged: `docker-ai`'s metadata call never returned, `docker
# info` against a healthy remote daemon gave no answer in 45 s, and this
# request against the same daemon took 2.5 s.
#
# HTTP/1.0 so the daemon closes the connection after one reply and the reply
# needs no chunked decoding. Unversioned path: every daemon serves `/info` at
# its own default API version.
_DAEMON_INFO_ARGV = ("docker", "system", "dial-stdio")
_DAEMON_INFO_REQUEST = b"GET /info HTTP/1.0\r\nHost: docker\r\n\r\n"

# Bounded so an unanswering transport is reported as "no answer arrived" within
# a few seconds, never a hang that reads as this invocation being stuck
# (cassini-ockg: "not a timeout/error treated as success" cuts both ways — a
# timeout must not read as success, and it must not silently BECOME one by
# waiting forever either).
_HANDSHAKE_TIMEOUT_S = 10.0

# Bounded for the same reason as _HANDSHAKE_TIMEOUT_S above, but shorter and
# independent: this is diagnostic output appended AFTER a DaemonRefused has
# already been decided, not part of the handshake itself, so a caller who
# just got refused has the least patience for a second slow subprocess. A
# few seconds is plenty for "docker context ls", which reads local state.
# "docker buildx ls" also asks every builder's own endpoint and can exceed it
# (cassini-nwan: 20 s with a wedged local daemon) -- `_topology_dump()` says
# so in the section itself rather than waiting it out.
#
# One budget per section, in the order the sections are printed, so a section
# is cut short only by its own. With one budget for both, a test that shrank
# it to time `buildx ls` out quickly cut `context ls` to the same 0.2 s, and
# a loaded machine made that section time out too (cassini-2i57.42).
_TOPOLOGY_TIMEOUT_S: dict[str, float] = {"context ls": 5.0, "buildx ls": 5.0}

# Cached per process, keyed on the endpoint the resolver currently answers —
# the same policy this module has always applied to a per-invocation daemon
# fact, and for the same reason: a fresh handshake on every
# daemon.py/_run_remote() call would double the round trips this module
# already spends per invocation, but a resolver whose answer genuinely
# changes mid-process (a rootful/rootless flip, a corrected cache) must not
# go on trusting a stale verification of the OLD endpoint.
_VERIFIED_DAEMON: tuple[str, VerifiedDaemon] | None = None

# Reentrancy guard for the blanket precondition daemon.py's argv entry point and
# `_run_remote()`
# (`pin_docker=True` branch) now enforce (identity roadmap step 3a,
# cassini-4ly5): `verified_daemon()`'s own second transport
# (`_probe_remote_transport()`) rides that exact pinned `_run_remote()` branch
# to ask the daemon a write-side call would reach — without this, that probe's
# call would call BACK into `verified_daemon()`, which is the thing it is in
# the middle of establishing. Set only around the two probes below, never left
# True on any exit path.
#
# THREAD-LOCAL, not a plain module global: `stats_app.py`'s TUI runs
# `box_stats()` (a read-side caller of this precondition) on a background
# thread (`run_worker(thread=True)`) so it never blocks the event loop, and a
# plain bool would leak across threads — a poll thread mid-handshake would
# make an UNRELATED thread's own write-side `daemon.Mutator` call (e.g. a kill
# action) skip verification entirely, which is precisely the unverified-write
# regression this task exists to close. A `threading.local()` scopes the
# skip to the exact call stack performing the handshake. Read via
# `getattr(_VERIFYING, "active", False)` everywhere, deliberately never a bare
# attribute access: a thread that has never entered `verified_daemon()` has no
# `.active` in its own thread-local storage at all, not a False one.
_VERIFYING = threading.local()


def handshake() -> bool:
    """True while THIS call stack is inside `verified_daemon()`'s own probes.

    The public seam over `_VERIFYING`, added by cassini-ry7g.1 so `daemon.py`
    can honour the reentrancy guard without importing a private. Thread-local
    by construction (see `_VERIFYING`'s own comment): a plain bool would let a
    poll thread mid-handshake make an unrelated thread's write-side call skip
    verification, which is the exact regression cassini-4ly5 closed.
    """
    return bool(getattr(_VERIFYING, "active", False))


def _daemon_identity_key() -> str:
    """What `daemon.py`'s CLI transport will actually reach for THIS process right now —
    the fact `_VERIFIED_DAEMON` is cached against, so a verification of one
    daemon can never go on silently answering for a later call whose
    resolved endpoint has since changed.

    A deliberate override (`_deliberate_daemon_override()`) IS the key when
    one is in effect — the exact address `docker_env()` honours verbatim for
    `daemon.py`'s CLI transport itself (off-box unconditionally; on-box too, per
    `docker_env()`'s own "a developer with CASSINI_LOCAL=1 pointing at an
    explicit daemon" comment), reused rather than re-derived. Using
    `_box_docker_endpoint()` unconditionally here (as before cassini-4ly5) —
    or, briefly, gating the override check on `not on_workload_host()` (the
    first cassini-4ly5 fix, which only closed the off-box half: cassini-4ly5's
    SECOND regression, all 15 TUI tests, was this exact on-box gap, live-
    reproduced against `tests/test_stats_tui_e2e.py`) — ignored the on-box
    case: a process running `CASSINI_LOCAL=1` with `DOCKER_HOST` deliberately
    pointed at some OTHER local daemon (a test's own dind container, a
    developer's alternate engine) would share `_box_docker_endpoint()`'s key
    with an unrelated verification of the real box, or vice versa, and go on
    trusting a verification for a daemon it never actually checked. Otherwise
    (no override at all — nothing set, or on-box with only the `unix://`/
    `ssh://` shapes `_deliberate_daemon_override()` treats as "not an
    override", see its own docstring) `_box_docker_endpoint()`'s derived
    address, exactly as before.
    """
    override = _deliberate_daemon_override()
    if override is not None:
        return override
    return _box_docker_endpoint()


def _parse_daemon_identity(output: str) -> tuple[str, bool] | None:
    """`(name, rootless)` from one `docker info --format {_DAEMON_INFO_FORMAT}`
    reply, or None when the reply is not a real answer — empty output, a
    template that failed to render, or JSON that will not parse. None here is
    what makes "no answer arrived" a distinguishable outcome from "answered,
    and disagrees" one level up in `verified_daemon()`.
    """
    output = output.strip()
    if not output or "|" not in output:
        return None
    name, _, security_json = output.partition("|")
    name = name.strip()
    if not name:
        return None
    try:
        options = json.loads(security_json)
    except (json.JSONDecodeError, ValueError):
        options = []
    rootless = isinstance(options, list) and "name=rootless" in options
    return name, rootless


def _parse_info_response(raw: bytes) -> tuple[str, bool] | None:
    """`(name, rootless)` from the daemon's raw `GET /info` reply, or None when
    the reply is not a real answer — the same contract `_parse_daemon_identity()`
    keeps for the rendered template, over the other transport's wire shape.

    A 200 status alone is NOT an answer (measured against a real 29.7.2
    daemon): a request stream closed before the reply arrives comes back
    `200 OK` with the body `null`, because the daemon cancels the request it
    was still answering. Only a JSON object carrying a non-empty `Name` counts.
    """
    head, separator, body = raw.partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].split()
    if not separator or len(status) < 2 or status[1] != b"200":
        return None
    try:
        info = json.loads(body)
    except ValueError:
        return None
    if not isinstance(info, dict):
        return None
    name = info.get("Name")
    if not isinstance(name, str) or not name.strip():
        return None
    options = info.get("SecurityOptions")
    rootless = isinstance(options, list) and "name=rootless" in options
    return name.strip(), rootless


@dataclass(frozen=True)
class _Unanswered:
    """One handshake probe that produced no daemon identity: WHICH probe, and
    HOW it failed.

    A timeout, a nonzero exit, and a reply that is not an identity used to
    collapse into one `None` and one sentence (cassini-nwan). They have
    different causes and different operator actions — a hung client, a refused
    connection, a daemon speaking something unexpected — so each is carried to
    the refusal in its own words."""

    probe: str
    why: str


def _unanswered_exit(probe: str, returncode: int, stderr: str) -> _Unanswered:
    said = stderr.strip().splitlines()
    return _Unanswered(probe, f"exited {returncode}: {said[-1] if said else '(nothing on stderr)'}")


def _unanswered_reply(probe: str, reply: str) -> _Unanswered:
    return _Unanswered(probe, f"answered, but not with a daemon identity: {reply.strip()[:200]!r}")


def _unanswered_timeout(probe: str) -> _Unanswered:
    return _Unanswered(probe, f"did not answer within {_HANDSHAKE_TIMEOUT_S:g}s")


def _probe_cli_transport() -> tuple[str, bool] | _Unanswered:
    """The identity `daemon.py`'s CLI transport reaches — a direct
    subprocess call rather than a call through `daemon.py`, so a
    timeout here is this function's own `TimeoutExpired`, not a second
    exception type `daemon.py` would have to be taught to raise.

    Same binary and same `docker_env()` as every `daemon.py` call, so the
    address is resolved exactly the way theirs is — but through
    `_DAEMON_INFO_ARGV`, which touches nothing on this machine except the
    route to the daemon (see that constant for why `docker info` is not it).

    The request goes in through a pipe whose write end stays open until the
    reply is back: closing it first is how a real daemon comes to answer
    `null` (see `_parse_info_response()`). The daemon ends the exchange
    itself, by closing an HTTP/1.0 connection.
    """
    probe = f"this machine's docker CLI (`{' '.join(_DAEMON_INFO_ARGV)}`, asked for the daemon's /info)"
    request_read, request_write = os.pipe()
    try:
        os.write(request_write, _DAEMON_INFO_REQUEST)
        result = subprocess.run(
            list(_DAEMON_INFO_ARGV),
            env=docker_env(),
            stdin=request_read,
            capture_output=True,
            check=False,
            timeout=_HANDSHAKE_TIMEOUT_S,
        )
    except TimeoutExpired:
        return _unanswered_timeout(probe)
    finally:
        os.close(request_read)
        os.close(request_write)
    if result.returncode != 0:
        return _unanswered_exit(probe, result.returncode, result.stderr.decode(errors="replace"))
    identity = _parse_info_response(result.stdout)
    if identity is None:
        return _unanswered_reply(probe, result.stdout.decode(errors="replace"))
    return identity


def _probe_remote_transport() -> tuple[str, bool] | _Unanswered:
    """The identity a `pin_docker_host()`-pinned `_run_remote()` reaches — the
    SECOND transport, addressed the way `ensure_image()`'s build and
    `daemon._POLL_SCRIPT` are (cassini-atty), which is exactly why this must be
    the one asked rather than reasoned about.

    Still `docker info`, deliberately: this runs ON the box, through the
    box's own docker CLI, and the commands that ride this transport (`docker
    compose build`) need that CLI's plugins to work. A plugin hung THERE is a
    true fact about the transport being verified, which a plugin hung on the
    client never was."""
    where = "locally" if on_host(host()) else f"over ssh to {host_phrase()}"
    probe = f"the pinned _run_remote() transport (`docker info`, run {where})"
    try:
        result = _run_remote(
            f"docker info --format {shlex.quote(_DAEMON_INFO_FORMAT)}",
            check=False,
            timeout=_HANDSHAKE_TIMEOUT_S,
        )
    except TimeoutExpired:
        return _unanswered_timeout(probe)
    if result.returncode != 0:
        return _unanswered_exit(probe, result.returncode, result.stderr)
    identity = _parse_daemon_identity(result.stdout)
    if identity is None:
        return _unanswered_reply(probe, result.stdout)
    return identity


def _cli_transport_is_pinned_to_host() -> bool:
    """True when `daemon.py`'s CLI transport resolves an endpoint naming `host()`'s OWN
    canonical daemon — the one the rootless-or-refuse requirement
    (cassini-ogvi) and the pinned `_run_remote()` transport's SSH-shaped
    corroboration both actually mean to be checking — as opposed to some
    OTHER daemon a caller pointed at on purpose (cassini-4ly5, root-caused
    from two separate live failures — see that task's notes for both
    incidents).

    `_run_remote()` never consults `DOCKER_HOST` to decide WHERE a command
    runs — only `on_host(host())` does (`["bash", "-c", cmd]` on the box,
    `["ssh", host(), cmd]` everywhere else, see its own body, cassini-2i57.43)
    — so a pinned probe is an ssh hop to `host()` whenever off-box, and a
    local call whenever on-box. That is exactly the right SECOND transport when
    the CLI transport's own endpoint is either already local to `host()`
    (`on_host(host())` with no override) or was itself derived FOR
    `host()` (`_box_docker_endpoint()`, the off-box no-override case): both
    transports are then two different ways of reaching the one daemon this
    process actually means, and that daemon IS `host()`'s own — the one
    obligated to answer rootless.

    The test below still asks `on_workload_host()`, and answers as
    `on_host(host())` would. They differ only on the workload host once
    cassini pinned another machine, and there `_deliberate_daemon_override()`
    never returns an `ssh://` address, so the off-box test (an override
    spelling out `ssh://{host()}`) is False exactly where this returns False.

    It stops meaning that the moment `_deliberate_daemon_override()` reports
    an override in effect — a raw `tcp://` address, a unix socket forwarded
    from elsewhere, an ssh hop to a DIFFERENT box entirely (the cassini-3g8
    "honour a deliberate override" case). The CLI transport honours that
    override verbatim and reaches the daemon the caller actually meant, which
    is, by definition, not necessarily `host()`'s own daemon — most ordinary
    docker installs a caller might deliberately point at (a developer's
    Docker Desktop, this suite's own dind test containers) are plainly,
    legitimately rootful, so the rootless requirement cannot apply to them.

    OFF-box, this ALSO means the pinned probe becomes actively wrong to run:
    it would still ssh to `host()` and ask IT to make sense of an address
    that is only meaningful relative to THIS process (a loopback port on the
    Mac, say) — asking the wrong machine a question it structurally cannot
    answer, not a sign the daemon disagreed or didn't respond. An override
    that happens to spell out `host()`'s own ssh address by hand is the one
    exception: it names the same machine the derived address would have, so
    both the corroboration and the rootless requirement remain meaningful.

    ON-box, an override does NOT send the pinned probe to a different
    machine — `remote_docker_host()`'s on-box branch reads the SAME resolved
    `docker_env()["DOCKER_HOST"]` the CLI transport itself just used (see its own
    docstring), so a pinned `_run_remote()` call on-box always agrees with
    the CLI transport by construction, override or not; skipping it here is not
    "avoiding a wrong-machine question" the way off-box is, it is "the
    second transport would only reconfirm the identical resolution the first
    one already gave" — cheap to skip, not unsafe to skip. What DOES still
    matter on-box is that the override is not `host()`'s own daemon, so
    rootless-or-refuse must not apply to it — the actual bug this half of the
    fix closes: cassini-4ly5's SECOND regression, all 15 TUI tests failing
    100% of the time, `tests/test_stats_tui_e2e.py` reaching a real dind
    daemon on purpose (`CASSINI_LOCAL=1` plus an explicit `DOCKER_HOST`) that
    is legitimately rootful and was being refused for it, live-reproduced via
    a real hung `cassini stats` TUI captured mid-run rendering exactly that
    refusal as its error banner, not a hang or a deadlock.
    """
    override = _deliberate_daemon_override()
    if override is None:
        return True
    if not on_workload_host():
        return override.startswith(f"ssh://{host()}")
    return False


def _topology_dump() -> str:
    """`docker context ls` + `docker buildx ls`, appended to every refusal
    message (cassini-ogvi's own requirement): an operator refused mid-launch
    must never have to reconstruct the machine's docker topology by hand from
    a bare name mismatch.

    Each call is bounded by its own budget in `_TOPOLOGY_TIMEOUT_S` and its
    own `try`, so a slow or hung secondary command degrades to a note in ITS
    OWN section rather than raising a second exception while a `DaemonRefused`
    is already being assembled -- the other section, and the refusal itself,
    still land (cassini-od81).

    Labelled as what it is (cassini-nwan): context, gathered after the refusal
    was decided, through this machine's default docker context rather than
    `docker_env()`. Unlabelled, `$ docker buildx ls (timed out after 5s)` was
    the most eye-catching line of a refusal it had no part in, and sent the
    reader after a builder."""
    sections = []
    if isinstance(_SOCKET_RESOLVER, _SocketResolver) and _SOCKET_RESOLVER.failure is not None:
        failure = _SOCKET_RESOLVER.failure()
        if failure is not None:
            sections.append(
                f"The Docker socket probe failed: {failure}. Using /var/run/docker.sock provisionally; "
                "the intended daemon's socket has not been confirmed. Discovery will retry."
            )
    sections.append(
        "This machine's docker client topology (diagnostic only — read after the refusal above "
        "was decided, and not the probe that decided this refusal):"
    )
    for command, timeout_s in _TOPOLOGY_TIMEOUT_S.items():
        try:
            result = subprocess.run(
                ["docker", *command.split()], capture_output=True, text=True, check=False, timeout=timeout_s
            )
        except TimeoutExpired:
            body = f"(timed out after {timeout_s:g}s — diagnostic only, see the heading above)"
        else:
            body = (result.stdout or result.stderr or "(no output)").strip()
        sections.append(f"$ docker {command}\n{body}")
    return "\n\n".join(sections)


def verified_daemon() -> VerifiedDaemon:
    """Refuse to proceed unless the daemon that ANSWERS is verified, not the
    one cassini merely addressed. Step 1 of the identity roadmap
    (cassini-ockg) — full rationale in that bead.

    Asks the daemon for its own `Name` and `SecurityOptions` over BOTH
    transports a write-side operation can take — `daemon.py`'s CLI
    environment, and a `pin_docker_host()`-pinned `_run_remote()` — and refuses
    (`DaemonRefused`) unless all three hold: an answer arrived on both (a
    timeout or nonzero exit is a REFUSAL, never a degrade-and-continue), both
    name the SAME daemon, and that daemon is rootless (`name=rootless` in
    SecurityOptions — a rootful daemon is a different machine, not a degraded
    mode of this one, per cassini-ogvi's owner decision).

    The question is the daemon's `/info` both times, but NOT the same command
    both times (cassini-nwan): the pinned transport runs `docker info` on the
    box, while `daemon.py`'s CLI transport sends the raw request, because
    `docker info` on the issuing machine also waits on every CLI plugin
    installed there and a hung one vetoed a healthy remote daemon. A refusal
    names each probe that failed and HOW (`_Unanswered`), and when exactly one
    transport answered it says which side of the daemon the fault is on.

    "Both transports" only when `_cli_transport_is_pinned_to_host()` says the
    two actually address the same machine (cassini-4ly5, root-caused from a
    live failure: see that task's notes). `_run_remote()`'s pinned transport
    is UNCONDITIONALLY an ssh hop to `host()` — it never consults `DOCKER_HOST`
    to decide WHERE to run, only what to export once there — so it can only
    corroborate the CLI transport when that transport is ALSO
    reaching `host()`, whether locally (`on_host(host())`) or via the
    derived ssh:// address. A deliberate off-box override that names some
    other daemon entirely (a `tcp://` loopback, a different box) makes the
    pinned probe meaningless: it would ask `host()` to answer for an address
    that means something only to THIS process, not to `host()` — asking the
    wrong machine a question it structurally cannot answer, not a sign the
    daemon disagreed or didn't respond. In that case this function trusts
    the CLI transport alone (the ONE transport a write-side call
    reaching that override will actually use), still requiring it to
    answer, still checking `CASSINI_EXPECTED_DAEMON` — but NOT requiring
    rootless. Rootless-or-refuse (cassini-ogvi) is itself a proxy for "is
    this really `host()`'s daemon" — the physical host's own dangerous
    silent-fallback daemon happens to be rootful, so a rootful answer on a
    transport meant to reach `host()` is evidence of landing on THAT daemon
    by accident. A caller who named a daemon on purpose was never at risk of
    that particular accident, and most ordinary docker installs (a
    developer's Docker Desktop, this suite's own dind test containers) are
    plainly, legitimately rootful — refusing them here would mean the one
    thing cassini-3g8 already decided must be honoured (a deliberate
    override) is honoured everywhere except by the one function meant to
    confirm what actually answered.

    Also checks `CASSINI_EXPECTED_DAEMON` when set — the name
    `lifecycle.start_run()` threads into the supervisor's own environment, so
    the supervisor's first daemon-touching call verifies against the SAME
    identity the client already verified, rather than re-deriving a fresh
    opinion from inside the container that could independently agree with
    itself while disagreeing with the client (cassini-qay.24.3's shape, one
    hop further down).

    Cached per process, keyed on the endpoint the socket resolver currently
    answers — checked once per invocation, never re-verified on every one of
    a launch's several docker-touching calls. A FAILED handshake is never
    cached (cassini-q3m9's lesson, applied
    here): the next call retries rather than trusting a remembered refusal
    that may have been a transient hiccup.

    Lazy. Nothing calls this at import time — a command that never touches the
    daemon (`cassini prime`) reaches no network at all. Previously (step 1,
    cassini-ockg) the only callers were explicit write-side entry points
    (launch, build, kill, reap, sync-that-deletes). Step 3a (cassini-4ly5)
    makes `daemon.py`'s argv entry point and the `pin_docker=True` branch of `_run_remote()`
    call this THEMSELVES as a blanket precondition, so every one of their
    ~150 existing call sites — read-side reporting included — now inherits it
    with zero churn. That is safe for reads specifically because it raises
    the SAME `DaemonRefused` a caller already had to handle for a network
    blip or an empty poll reply; read-side reporting (stats.box_stats(),
    top.snapshot(), main.reconcile()) already narrows its `except Exception`
    around the one call that can fail environmentally and converts it to
    `Reading.UNKNOWN`, never a crash — verified live for this task, see
    cassini-4ly5's completion notes. The explicit calls at the original
    write-side entry points are UNCHANGED and still run: several are load-
    bearing beyond the precondition itself — `start_run()` threads the
    returned name into `CASSINI_EXPECTED_DAEMON`; `supervisor.run()` refuses
    before acquiring a slot rather than after; `push_box_copy()` guards a raw
    rsync subprocess call over sync.py's own transport, which this
    precondition never touches at all — see those call sites for why.

    REENTRANCY: `_probe_remote_transport()` below rides the exact
    `pin_docker=True` branch of `_run_remote()` that now calls this function —
    it has to, to ask the SAME pinned transport a write-side call would reach.
    The `_VERIFYING` thread-local (module-level, see its own comment) is set
    around both probes so that inner call recognizes it is already inside the
    handshake establishing verification and does not call back into it. Set
    even when the pinned transport ends up unasked (not `pinned_to_host`
    below) — cheap, and keeps the guard's scope simple: "we are inside
    `verified_daemon()`'s own handshake" for its entire body, not conditional
    on which branch that handshake happens to take.
    """
    global _VERIFIED_DAEMON
    key = _daemon_identity_key()
    if _VERIFIED_DAEMON is not None and _VERIFIED_DAEMON[0] == key:
        return _VERIFIED_DAEMON[1]

    pinned_to_host = _cli_transport_is_pinned_to_host()
    _VERIFYING.active = True
    try:
        cli_identity = _probe_cli_transport()
        remote_identity = _probe_remote_transport() if pinned_to_host else cli_identity
    finally:
        _VERIFYING.active = False
    intended = f"the daemon at {key}"

    if isinstance(cli_identity, _Unanswered) or isinstance(remote_identity, _Unanswered):
        # `remote_identity` is `cli_identity` itself when `not pinned_to_host`
        # (the fallback above): the pinned transport was never asked, so
        # reporting it as a second failure would misattribute the SAME
        # failure to a probe that never ran.
        asked = (cli_identity, remote_identity) if pinned_to_host else (cli_identity,)
        failed = "".join(f"\n  - {p.probe} {p.why}" for p in asked if isinstance(p, _Unanswered))
        if not isinstance(remote_identity, _Unanswered):
            # cassini-nwan: the daemon answered where it lives, so what is
            # left is the issuing machine's own route to it. Said outright,
            # because a refusal that only named the endpoint read as a box or
            # network fault and the wrong machine got debugged.
            verdict = (
                f"The daemon itself is up: {remote_identity[0]!r} answered the pinned _run_remote() "
                "transport. So the fault is between this machine's docker CLI and the daemon, not in "
                "the daemon."
            )
        elif not isinstance(cli_identity, _Unanswered):
            verdict = (
                f"The daemon itself is up: {cli_identity[0]!r} answered this machine's docker CLI. So "
                "the fault is on the pinned _run_remote() transport, not in the daemon."
            )
        elif pinned_to_host:
            verdict = "Neither transport reached a daemon."
        else:
            verdict = "That is the only transport a deliberately named daemon is asked over."
        raise DaemonRefused(
            f"refusing to proceed: intended to reach {intended}, but:{failed}\n{verdict} A probe "
            f"that produced no identity verifies nothing.\n\n{_topology_dump()}"
        )

    cli_name, cli_rootless = cli_identity
    remote_name, remote_rootless = remote_identity
    if cli_name != remote_name:
        raise DaemonRefused(
            f"refusing to proceed: intended to reach {intended}, but the two transports named "
            f"DIFFERENT daemons — the CLI transport answered {cli_name!r}, the pinned _run_remote() "
            f"answered {remote_name!r}. Acting now would be exactly cassini-atty's shape: one "
            "transport addressing a daemon the other one never confirmed.\n\n"
            f"{_topology_dump()}"
        )
    if pinned_to_host and not (cli_rootless and remote_rootless):
        # Rootless-or-refuse is a proxy for "is this really host()'s daemon",
        # not a rule about daemons in general — cassini-ogvi's owner decision
        # exists because the physical host's OWN daemon (the dangerous
        # silent-fallback target, the one that panicked its kernel) is
        # rootful, so a rootful answer on the transport meant to reach
        # host() means the SAME daemon this process is trying not to reach
        # by accident. That reasoning has nothing to say about a daemon a
        # caller named ON PURPOSE — guarded by `pinned_to_host` in this same
        # condition, so a rootful `cli_identity` never raises here when one
        # is in effect (see this function's own docstring for the full
        # argument).
        raise DaemonRefused(
            f"refusing to proceed: {cli_name!r} answered on both transports but is not rootless "
            f"(CLI transport rootless={cli_rootless}, _run_remote() rootless={remote_rootless}). A "
            "rootful daemon is a different machine, not a degraded mode of this one.\n\n"
            f"{_topology_dump()}"
        )

    expected = os.environ.get("CASSINI_EXPECTED_DAEMON")
    if expected and expected != cli_name:
        raise DaemonRefused(
            f"refusing to proceed: this process expected daemon {expected!r} (CASSINI_EXPECTED_DAEMON, "
            f"set by whoever launched it) but the handshake reached {cli_name!r} instead. The daemon "
            "the client verified is not the daemon this process is talking to.\n\n"
            f"{_topology_dump()}"
        )

    # `rootless=True` when `pinned_to_host` — guaranteed above, since the
    # branch just above refuses otherwise. Otherwise the CLI transport's own
    # honest answer: a daemon named on purpose has no rootless requirement to
    # satisfy (see the branch above), so this field reports what it actually
    # is rather than asserting a property never checked.
    verified = VerifiedDaemon(name=cli_name, rootless=cli_rootless, endpoint=key)
    _VERIFIED_DAEMON = (key, verified)
    return verified


# `client()` (docker-py) was REMOVED here.
#
# It was the wrong tool for a REMOTE daemon. docker-py is chatty by design — a
# containers.list() is followed by a full inspect per container — and its ssh
# adapter opens a connection per request. Over an ssh tunnel that measured 4.57s
# against 0.46s for a raw `ssh docker ps` doing the same work, and the pooled
# connections exhausted the descriptor table until `cassini top` died with
# OSError(24, 'Too many open files').
#
# Meanwhile lifecycle.py had 26 call sites through the docker CLI and none through
# the client: the package already had one transport, and this was a second,
# nearly-dead one kept alive beside it.
#
# The rule now: ONE transport (the docker CLI, which daemon.py alone drives, and
# _run_remote), and the box aggregates.
# Python earns its place in the MODEL — labels, phase, liveness, the reaper
# policy — which are pure and tested. Not in wrapping a socket.


_PRUNE_SH = r"""
cd "$1" 2>/dev/null || exit 0
n=0
while IFS= read -r -d '' f; do
  if [ ! -e "$f" ] && [ ! -L "$f" ]; then continue; fi
  rm -f -- "$f" || continue
  n=$((n+1))
  printf '    %s\n' "$f" >&2
  d=${f%/*}
  if [ "$d" = "$f" ]; then d=.; fi
  case "$f" in
    *.py) b=${f##*/}; rm -f -- "$d/__pycache__/${b%.py}."*.pyc 2>/dev/null ;;
  esac
  if [ "$d" != "." ]; then rmdir -p --ignore-fail-on-non-empty -- "$d" 2>/dev/null; fi
done
printf '%s\n' "$n"
"""

_REMOTE_CAP_SET_SH = f"""
set -e
d="$1/{slots.SLOTS_DIR}"
count="$2"
mkdir -p "$d"
chmod {oct(slots.DIR_MODE)[2:]} "$d" 2>/dev/null || true
cap="$d/{slots.CAP_NAME}"
prev=$(cat "$cap" 2>/dev/null || true)
tmp=$(mktemp "$d/.cap-XXXXXX")
printf '%s\\n' "$count" > "$tmp"
chmod {oct(slots.SLOT_MODE)[2:]} "$tmp"
mv "$tmp" "$cap"
i=0
while [ "$i" -lt "$count" ]; do
  f="$d/sa-slot-$i"
  [ -e "$f" ] || : > "$f"
  chmod {oct(slots.SLOT_MODE)[2:]} "$f" 2>/dev/null || true
  i=$((i+1))
done
printf '%s\\n' "$prev"
"""


def _writable_probe_cmd(dir_path: str, marker: str) -> str:
    """Shell snippet: create+remove a throwaway file directly inside
    `dir_path` (never inside a subdirectory of it -- a subdirectory this
    identity itself already owns proves nothing about `dir_path` itself),
    echoing `{marker}_OK`/`{marker}_MISSING`. `mkdir -p` first so a
    not-yet-existing directory (e.g. .slots on a box nobody has provisioned
    yet) is created rather than misreported as unwritable."""
    quoted = shlex.quote(dir_path)
    return (
        f"mkdir -p {quoted} 2>/dev/null; "
        f"f={quoted}/.preflight-$$; "
        f'{{ : > "$f"; }} 2>/dev/null && rm -f "$f" && echo {marker}_OK || echo {marker}_MISSING'
    )


_HOST_SHIMS = (
    'cg_s=$(pgrep -a -u "$cg_u" containerd-shim 2>/dev/null); '
    '[ $? -le 1 ] && echo "shims=ok $(printf \'%s\' "$cg_s" | grep -c .)"; '
    "printf '%s\\n' \"$cg_s\" | grep -o -- '-id [0-9a-f]*'"
)
_UNMANAGED_PROBE = (
    f"echo '---UNMANAGED---'; cg_u=$(id -u); "
    "cg_d=__CASSINI_CGROUP_ROOT__/user.slice/user-$cg_u.slice/user@$cg_u.service/user.slice; "
    f"{_HOST_SHIMS}; "
    '[ -d "$cg_d" ] && echo cgroups=yes && ( cd "$cg_d" || exit 0; '
    "find docker-*.scope -name cgroup.procs -exec grep -Hc . {} +; "
    "grep -H . docker-*.scope/memory.current ) 2>/dev/null; "
    f"{_HOST_SHIMS} || true"
)

# One remote read for the host facts Docker cannot answer. Deliberately plain
# shell with no decision in it: the previous 190-line embedded probe is what
# made four copies of a liveness rule possible.
_HOST_PROBE = (
    "echo cpus=$(nproc); echo ---; "
    "cat /proc/loadavg; echo ---; "
    "grep -E '^(MemTotal|MemAvailable):' /proc/meminfo; echo ---; "
    "cat /proc/pressure/cpu 2>/dev/null || true; "
    f"{_UNMANAGED_PROBE}"
)


def _box_path(path: str, *, expand_tilde: bool = True) -> str:
    """Quote a path as data, optionally expanding only its leading home marker."""
    if expand_tilde and path.startswith("~/"):
        return '"$HOME"/' + shlex.quote(path[2:])
    if expand_tilde and path == "~":
        return '"$HOME"'
    return shlex.quote(path)


# Fixed host fact shared by the socket discovery and the fresh-builder
# handshake. Only runtime derives a remote user's uid; daemon.py adds its
# Docker-specific context and identity checks around this shell expression.
_ROOTLESS_USER_RUNTIME_DIR_SH = "/run/user/$(id -u)"


def probe_box_socket(*, timeout: float) -> CompletedProcess:
    """Discover the rootless socket without consulting its own resolver."""
    return _run_remote(
        f'if [ -S "${{XDG_RUNTIME_DIR:-{_ROOTLESS_USER_RUNTIME_DIR_SH}}}/docker.sock" ]; '
        f'then echo "${{XDG_RUNTIME_DIR:-{_ROOTLESS_USER_RUNTIME_DIR_SH}}}/docker.sock"; '
        "else echo /var/run/docker.sock; fi",
        check=False,
        pin_docker=False,
        timeout=timeout,
    )


def run_slot_script(args: tuple[str, ...], *, host: str, timeout: float) -> CompletedProcess:
    """Run this checkout's slot protocol; arguments are data, source is fixed."""
    return _run_remote(
        "python3 - " + shlex.join(args),
        input=Path(slots.__file__).read_text(),
        check=False,
        pin_docker=False,
        timeout=timeout,
        host=host,
    )


def source_hashes(dest: str) -> CompletedProcess:
    """List the build context's file hashes in deterministic path order."""
    return _run_remote(
        f"cd {shlex.quote(dest)} && "
        "find . -type f -not -path './.git/*' -print0 | LC_ALL=C sort -z | xargs -0 sha256sum",
        check=False,
    )


def recent_worktrees(roots: tuple[str, ...], *, days: int) -> CompletedProcess:
    """List recently touched worktree directories under roots that exist."""
    # Keep one shell argument per root, including roots containing spaces.
    # Prefix relative paths so find can never interpret them as predicates.
    paths = tuple(root if root.startswith("/") else "./" + root for root in roots)
    return _run_remote(
        f'set --; for r in {shlex.join(paths)}; do [ -d "$r" ] && set -- "$@" "$r"; done; '
        'if [ "$#" -gt 0 ]; then find "$@" -maxdepth 1 -mindepth 1 -type d '
        f"-mtime -{int(days)} -printf '%f\\n'; fi",
        check=False,
    )


def try_make_launch_lock(lock_dir: str) -> CompletedProcess:
    """Atomically create a launch lock and stamp the owning host's clock."""
    return _run_remote(
        f"mkdir -p {shlex.quote(os.path.dirname(lock_dir))} 2>/dev/null; "
        f"mkdir {shlex.quote(lock_dir)} 2>/dev/null "
        f"&& date +%s > {shlex.quote(lock_dir + '/owner')} 2>/dev/null; echo $?",
        check=False,
    )


def ensure_box_directory(path: str, *, host: str | None = None, expand_tilde: bool = False) -> CompletedProcess:
    """Create a directory on the invocation host or an explicitly named builder."""
    return _run_remote(f"mkdir -p {_box_path(path, expand_tilde=expand_tilde)}", pin_docker=host is None, host=host)


def remove_box_tree(path: str, *, host: str | None = None, expand_tilde: bool = False) -> CompletedProcess:
    """Remove a tree on the invocation host or an explicitly named builder."""
    return _run_remote(
        f"rm -rf {_box_path(path, expand_tilde=expand_tilde)}", check=False, pin_docker=host is None, host=host
    )


def set_box_cap(base: str, count: int) -> CompletedProcess:
    """Replace the remote slot cap with the slot module's modes and semantics."""
    return _run_remote(f"bash -c {shlex.quote(_REMOTE_CAP_SET_SH)} bash {shlex.quote(base)} {int(count)}")


_EXPORT_LOCAL_BIN = 'export PATH="$HOME/.local/bin:$PATH"; '
UV_INSTALL_COMMAND = "curl -LsSf https://astral.sh/uv/install.sh | sh"
_UV_CHECK_CMD = f"{_EXPORT_LOCAL_BIN}command -v uv >/dev/null 2>&1 && echo UV_OK || echo UV_MISSING"


def reinstall_box_copy(root: str, *, lock_file: str, wait_s: int, editable: bool) -> CompletedProcess:
    """Reinstall the synced Cassini copy under its existing remote flock."""
    inner = (
        f"{_EXPORT_LOCAL_BIN}uv tool install --reinstall" + (" --editable" if editable else "") + f" {_box_path(root)}"
    )
    cmd = f"flock -w {int(wait_s)} {_box_path(root + '/' + lock_file)} -c {shlex.quote(inner)}"
    return _run_remote(cmd, check=False)


def probe_box_readiness(base: str) -> CompletedProcess:
    """Check uv and writability of the base and slots directory without a daemon pin."""
    return _run_remote(
        f"{_UV_CHECK_CMD}; {_writable_probe_cmd(base, 'BASE')}; {_writable_probe_cmd(base + '/.slots', 'SLOTS')}",
        check=False,
        pin_docker=False,
    )


def install_box_uv() -> CompletedProcess:
    """Install the box identity's uv using the fixed upstream installer."""
    return _run_remote(UV_INSTALL_COMMAND, check=False, pin_docker=False)


def check_box_uv() -> CompletedProcess:
    """Check the box identity's uv on its login-shell PATH."""
    return _run_remote(_UV_CHECK_CMD, check=False, pin_docker=False)


def prune_mirror_files(dest: str, list_path: str) -> CompletedProcess:
    """Prune a mirror from a previously shipped NUL-separated path list."""
    cmd = (
        f"bash -c {shlex.quote(_PRUNE_SH)} bash {shlex.quote(dest)} "
        f"< {shlex.quote(list_path)}; rc=$?; rm -f {shlex.quote(list_path)}; exit $rc"
    )
    return _run_remote(cmd)


def mirror_files(dest: str, skip_dirs: tuple[str, ...]) -> CompletedProcess:
    """List mirror files/links without descending into named generated directories."""
    prunes = " ".join(f"-name {shlex.quote(d)} -prune -o" for d in skip_dirs)
    cmd = f"cd {shlex.quote(dest)} 2>/dev/null && find . {prunes} -type f -print0 -o -type l -print0 || true"
    return _run_remote(cmd, check=False, text=False)


def _host_probe(*, cgroup_root: str = "/sys/fs/cgroup", include_disk: bool = False) -> str:
    probe = _HOST_PROBE.replace("__CASSINI_CGROUP_ROOT__", shlex.quote(cgroup_root))
    return probe + ("\necho '---DISK---'\ndf -h /srv 2>/dev/null | tail -1" if include_disk else "")


def host_facts(*, cgroup_root: str = "/sys/fs/cgroup") -> CompletedProcess:
    """Read fixed /proc and cgroup host facts for the remote login identity."""
    return _run_remote(_host_probe(cgroup_root=cgroup_root), check=False)


def read_controller_journal(host: str, query: dict, *, timeout: float) -> CompletedProcess:
    """Read exact run evidence using the bundled standalone journal reader."""
    # Keep the standalone reader with its journal owner without importing
    # journal -> controller -> runtime back into the transport. The resource
    # and constant are fixed here; request data never selects code.
    source = Path(__file__).with_name("fleet").joinpath("journal.py").read_text()
    script = next(
        ast.literal_eval(node.value)
        for node in ast.parse(source).body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_CONTROLLER_READER" for target in node.targets)
    )
    return _run_remote(
        "python3 -c " + shlex.quote(script),
        input=json.dumps(query),
        host=host,
        pin_docker=False,
        check=False,
        timeout=timeout,
    )


def read_controller_costs(host: str, request: dict, *, timeout: float) -> CompletedProcess:
    """Read bounded current+rotated billing evidence through one fixed reader."""
    script = Path(__file__).with_name("fleet").joinpath("journal_history.py").read_text()
    return _run_remote(
        "python3 -c " + shlex.quote(script),
        input=json.dumps(request),
        host=host,
        pin_docker=False,
        check=False,
        timeout=timeout,
    )


def price_fleet_resource(request: str, *, timeout_s: float) -> CompletedProcess:
    """One fixed local read-only SDK worker with an owned process-group bound.

    SDK backoff and credential subprocesses cannot outlive this operation.
    No caller can select executable, module, shell text or argv.
    """
    if not 0 < timeout_s <= 10:
        raise ValueError("pricing worker timeout must be greater than zero and at most10s")
    command = [sys.executable, "-m", "cassini.fleet.pricing_worker"]
    with subprocess.Popen(
        command,
        env=dict(os.environ),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(request, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise TimeoutExpired(command, timeout_s) from None
        return CompletedProcess(command, process.returncode, stdout, stderr)


def read_controller_archive(host: str, request: dict, *, timeout: float) -> CompletedProcess:
    """Retrieve one locked archive snapshot using the bundled standalone reader."""
    script = Path(__file__).with_name("fleet").joinpath("archive_reader.py").read_text()
    return _run_remote(
        "python3 -c " + shlex.quote(script),
        input=json.dumps(request),
        host=host,
        pin_docker=False,
        check=False,
        timeout=timeout,
    )


def read_completed_inventory(host: str, request: dict, *, timeout: float) -> CompletedProcess:
    """Inventory results or stage/release a private snapshot using fixed source.

    Workload files are read through no-follow descriptors. Snapshot writes are
    restricted to private token-owned temporary directories, never run trees.
    """
    script = Path(__file__).with_name("fleet").joinpath("completed_inventory.py").read_text()
    return _run_remote(
        "sudo -n python3 -c " + shlex.quote(script),
        input=json.dumps(request),
        host=host,
        pin_docker=False,
        check=False,
        timeout=timeout,
    )


# The deployed controller and uv tool installation use these paths. PATH
# remains usable for a system installation. Only worker identity and the
# final-fence flag vary; callers cannot select an executable or shell source.
_CONTROLLER_INGEST_COMMAND = (
    'for executable in "$HOME/cassini-fleet/.venv/bin/cassini" "$HOME/.local/bin/cassini"; do '
    'if [ -x "$executable" ]; then exec "$executable" fleet ingest "$@"; fi; done; '
    'exec cassini fleet ingest "$@"'
)


def ingest_controller(host: str, *, machine: str, server_id: str, final: bool, timeout: float) -> CompletedProcess:
    """Request a fixed deployed ingestion operation for one exact worker."""
    if any(not isinstance(value, str) or not value or "\0" in value for value in (machine, server_id)):
        raise ValueError("controller ingestion requires literal machine and server identity strings without NUL")
    if type(final) is not bool:
        raise TypeError("controller ingestion final flag must be a bool")
    argv = ["sh", "-c", _CONTROLLER_INGEST_COMMAND, "cassini-ingest", "--server-id", server_id, "--json"]
    if final:
        argv.append("--final")
    argv.extend(["--", machine])
    return _run_remote(shlex.join(argv), host=host, pin_docker=False, check=False, timeout=timeout)
