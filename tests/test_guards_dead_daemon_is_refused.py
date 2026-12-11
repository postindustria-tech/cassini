"""STRUCTURAL GUARD for cassini-1686: a test's "no daemon" must REFUSE, not go unanswered.

Two fixtures stood in for an unreachable daemon by binding a loopback port
without listening on it and pointing DOCKER_HOST there, on the belief that
"every connection is refused". On macOS it is not: XNU drops a SYN to a bound
socket that is not listening, so connect() waits 7.8s for the kernel to give
up, racing the docker client's own 10s dial deadline. Kernel first gave "Cannot
connect to the Docker daemon at ..."; deadline first gave "dial tcp ...: i/o
timeout". One purge test asserted the first and failed under parallel load,
and every docker call there took 25.5s.

The fix aims DOCKER_HOST at port 0, which no socket can ever listen on, so the
connect fails in the kernel at once. This guard keeps the unanswered form from
coming back: no test module that names DOCKER_HOST may bind a socket in a
function that does not also listen on it.

AST-based, so formatting does not matter. The scope is the MODULE, not the
function, because a bind in a helper and DOCKER_HOST in the fixture that calls
it is the same disease (meta-test below).
"""

from __future__ import annotations

import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parent


def _calls(node: ast.AST, method: str) -> list[ast.Call]:
    return [
        n
        for n in ast.walk(node)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == method
    ]


def _names_docker_host(tree: ast.AST) -> bool:
    for n in ast.walk(tree):
        if isinstance(n, ast.Constant) and n.value == "DOCKER_HOST":
            return True
        if isinstance(n, ast.keyword) and n.arg == "DOCKER_HOST":
            return True
    return False


def unanswered_binds(source: str) -> list[int]:
    """Line numbers of every `.bind(...)` in a function that never calls
    `.listen(...)`, when the module also names DOCKER_HOST; otherwise []."""
    tree = ast.parse(source)
    if not _names_docker_host(tree):
        return []
    found = []
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and not _calls(fn, "listen"):
            found += [c.lineno for c in _calls(fn, "bind")]
    return sorted(set(found))


def test_no_test_stands_in_for_a_dead_daemon_with_a_port_nobody_answers() -> None:
    offenders = {f"{p.name}:{line}" for p in sorted(TESTS.glob("*.py")) for line in unanswered_binds(p.read_text())}
    assert not offenders, (
        f"a bound-but-not-listening socket used as a dead daemon: {sorted(offenders)}. macOS drops the SYN, "
        "so every docker call there races the kernel's 7.8s give-up against the client's 10s dial deadline "
        "and its error wording depends on which wins (cassini-1686). Use DOCKER_HOST=tcp://127.0.0.1:0, "
        "which fails at once."
    )


_OLD_FIXTURE = """
import socket
def no_daemon(monkeypatch):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    monkeypatch.setenv("DOCKER_HOST", f"tcp://127.0.0.1:{sock.getsockname()[1]}")
    yield
    sock.close()
"""


def test_positive_the_fixture_cassini_1686_found_is_caught() -> None:
    assert unanswered_binds(_OLD_FIXTURE) == [5]


def test_negative_port_zero_is_not_flagged() -> None:
    src = 'def no_daemon(monkeypatch):\n    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:0")\n'
    assert unanswered_binds(src) == []


def test_negative_a_listening_server_is_not_flagged() -> None:
    src = (
        "import socket\n"
        "def server(monkeypatch):\n"
        "    s = socket.socket()\n"
        "    s.bind(('127.0.0.1', 0))\n"
        "    s.listen(1)\n"
        "    monkeypatch.setenv('DOCKER_HOST', f'tcp://127.0.0.1:{s.getsockname()[1]}')\n"
    )
    assert unanswered_binds(src) == []


def test_negative_a_bind_in_a_module_that_never_names_docker_host_is_not_flagged() -> None:
    src = "import socket\ndef free_port():\n    s = socket.socket()\n    s.bind(('127.0.0.1', 0))\n"
    assert unanswered_binds(src) == []


def test_would_be_missed_a_bind_in_a_helper_and_the_address_set_elsewhere() -> None:
    """A per-function scan misses this: the bind and DOCKER_HOST sit in
    different functions, and the address goes in through os.environ."""
    src = (
        "import os, socket\n"
        "def _held_port():\n"
        "    s = socket.socket()\n"
        "    s.bind(('127.0.0.1', 0))\n"
        "    return s\n"
        "def no_daemon():\n"
        "    s = _held_port()\n"
        "    os.environ['DOCKER_HOST'] = f'tcp://127.0.0.1:{s.getsockname()[1]}'\n"
    )
    assert unanswered_binds(src) == [4]
