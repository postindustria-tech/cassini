"""Where docker is, on the machine docker runs on.

This module used to answer four questions: the test uid, the test gid, the docker
socket's group, and the shared `ci` group. All four existed to manufacture, by
hand, a file-ownership outcome that a ROOTLESS daemon produces for free — a
container running as root writes files owned by the invoking user.

Measured on the box before deleting them:

    docker run --rm -v /tmp/probe:/out alpine sh -c 'touch /out/f; id -u'
    container uid 0  ->  host file uid=1003 gid=1003 (sacirunner)

So `--user uid:gid`, TEST_UID, TEST_GID, the shared `ci` group, the setgid bits,
the umask and the two repair passes are all gone. Not deprecated, not shimmed —
removed. They were a workaround for a root daemon, and there is no longer a root
daemon.

One question survives, and rootless is why it has to: an unprivileged daemon
cannot write to /var/run, so it listens on a per-user socket.
"""

from __future__ import annotations

import os
import threading
import time
from functools import lru_cache

from cassini.runtime import SSH_CONNECT_TIMEOUT_S, TimeoutExpired, host, on_host, probe_box_socket

CACHE_OPT_OUT = "CASSINI_NO_SOCKET_CACHE"

# The socket probe's bound on its whole round trip (cassini-074f). The probe is
# the first ssh of every command that touches the daemon, and its command is an
# instant `[ -S ]` test, so the round trip is a connect, a login and that test:
# the connect bound, with as long again for the login and the session to start.
# A cold round trip through the owner's ProxyJump took 0.9-1.4 s (2026-11-24).
# Past it the box answered and never ran the command, as a box whose sshd is up
# while its sessions hang does, and the probe ends as a probe that could not
# be taken: the documented default (docker_socket()), after which the
# handshake refuses the box by name.
SOCKET_PROBE_TIMEOUT_S = 2 * SSH_CONNECT_TIMEOUT_S
# A failed probe is provisional. Bound retry pressure even when many polls ask.
SOCKET_PROBE_RETRY_S = 1.0
_DEFAULT_SOCKET = "/var/run/docker.sock"


def docker_socket() -> str:
    """The daemon socket path, on the machine docker runs on.

    Rootful docker listens on /var/run/docker.sock. Rootless docker listens on a
    per-user socket under XDG_RUNTIME_DIR — /run/user/<uid>/docker.sock — because
    an unprivileged daemon cannot write to /var/run.

    The supervisor bind-mounts this so it can create the run's own containers, so
    a hardcoded path is the single thing that stops the same code working under
    either daemon. Asked of the machine rather than assumed, for the same reason
    the uid, gid and docker group already are.

    DOCKER_HOST wins when it names a unix socket: that is the caller stating
    which daemon they mean, and overriding it is the addressing bug this project
    has now shipped twice.

    check=False on the probe: every daemon-touching command resolves its
    context through this function (via runtime.set_socket_resolver), so an
    unreachable box must degrade to the documented rootful default here
    rather than raise — mirrors top.py's host_stats(), which answers the
    same "is the box even there" question the same way (cassini-qay.33).

    LIVES HERE because tests/test_import_boundaries.py refused it in runtime.py —
    the probe derives a uid, and only this module may. The guard was right: under
    rootless the socket path IS a per-user identity fact, of exactly the same
    kind as the uid, the gid and the docker group beside it.

    Confirmed discovery is cached per target for the process. A failed or
    timed-out probe returns the rootful default provisionally, and can retry
    one second after it ends. Failure is never promoted to confirmed discovery.
    Concurrent callers share the probe and its retry deadline.

    That cache is process-global state, and a test suite is the one caller for
    which "the answer cannot change mid-invocation" is false: pytest-randomly
    picks a fresh order and --dist loadscope a fresh module-to-worker mapping on
    every run, so whichever test resolved the socket FIRST decided the answer
    for every later test in that worker. monkeypatch restores an environment
    variable at teardown; it cannot restore an lru_cache. That is cassini-5qh,
    and it is the THIRD time this exact leak has landed — ci_group_id's cache
    was the first, and tests/test_identity.py's own autouse fixture was a
    correct fix scoped to one module, which is why it did not stop this one.

    So the cache is not something each test author must remember to clear. It is
    switched OFF for the whole suite via CACHE_OPT_OUT, which tests/conftest.py
    sets once per worker. The switch lives HERE, inside the function, rather
    than in conftest, because both real callers capture the function OBJECT at
    import time — cassini/lifecycle.py's `import docker_socket as
    runtime_docker_socket` and cassini/main.py's `set_socket_resolver(
    identity.docker_socket)` — so monkeypatching this module's attribute would
    reach neither of them. A branch both aliases execute is the only mechanism
    that cannot be escaped by adding a third alias.

    The optimisation keeps its own test rather than being taken on trust: see
    tests/test_identity.py::TestTheCacheIsRealAndIsOffForTheSuite.
    """
    return _resolve()


def _resolve() -> str:
    # Explicit caller intent must win even after a successful cached discovery.
    if os.environ.get(CACHE_OPT_OUT) or os.environ.get("DOCKER_HOST", "").startswith("unix://"):
        return _resolve_docker_socket()
    return _discovery().resolve()


def _discovery() -> _SocketDiscovery:
    target = host()
    return _cached_docker_socket(target, on_host(target))


def docker_socket_probe_failure() -> str | None:
    """The latest failed discovery for this target, without probing again.

    Registered with runtime alongside docker_socket() so a handshake refusal
    can explain that its rootful address was provisional. Tests bypass all
    cached state, including this diagnostic, via the same suite opt-out.
    """
    if os.environ.get(CACHE_OPT_OUT) or os.environ.get("DOCKER_HOST", "").startswith("unix://"):
        return None
    return _discovery().failure


class _SocketProbeFailed(Exception):
    pass


class _SocketDiscovery:
    def __init__(self) -> None:
        self.socket: str | None = None
        self.failure: str | None = None
        self.retry_after = 0.0
        self.lock = threading.Lock()

    def resolve(self) -> str:
        with self.lock:
            if self.socket is not None:
                return self.socket
            if time.monotonic() < self.retry_after:
                return _DEFAULT_SOCKET
            try:
                self.socket = _probe_docker_socket()
            except _SocketProbeFailed as exc:
                self.failure = str(exc)
                # Start the floor after completion, including a slow timeout.
                self.retry_after = time.monotonic() + SOCKET_PROBE_RETRY_S
                return _DEFAULT_SOCKET
            self.failure = None
            return self.socket


@lru_cache(maxsize=1)
def _cached_docker_socket(target: str, local: bool) -> _SocketDiscovery:
    # Both address and transport matter: a process can change its fleet target.
    return _SocketDiscovery()


def _resolve_docker_socket() -> str:
    """Uncached path resolver; the suite stubs this seam to keep aliases local."""
    try:
        return _probe_docker_socket()
    except _SocketProbeFailed:
        return _DEFAULT_SOCKET


def _probe_docker_socket() -> str:
    """A confirmed socket path, or a failure distinct from a rootful answer."""
    ambient = os.environ.get("DOCKER_HOST", "")
    if ambient.startswith("unix://"):
        return ambient[len("unix://") :]
    try:
        result = probe_box_socket(timeout=SOCKET_PROBE_TIMEOUT_S)
    except TimeoutExpired as exc:
        raise _SocketProbeFailed(f"timed out after {SOCKET_PROBE_TIMEOUT_S:g}s") from exc
    sock = result.stdout.strip()
    if result.returncode != 0:
        raise _SocketProbeFailed(f"exited with status {result.returncode}")
    if not sock:
        raise _SocketProbeFailed("returned no socket path")
    return sock


# The split above moved the cache onto a private name, but `cache_clear` was
# already part of this function's surface. Re-exported rather than dropped, so
# the split is invisible to callers and tests/test_identity.py's fixture keeps
# working unchanged.
docker_socket.cache_clear = _cached_docker_socket.cache_clear  # type: ignore[attr-defined]
