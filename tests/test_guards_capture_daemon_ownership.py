"""cassini-0sy: nothing may put a container on the REAL local daemon unowned.

The capture harness creates containers in two places: inside a per-session dind
daemon (`host=` is passed), where cleanup is the daemon's own destruction, and
on THIS MACHINE'S daemon (no `host=`), where the only cleanup is a `finally`
that a SIGKILL skips. The second kind is the one that leaks, and it leaked
seven privileged dind daemons aged 4h to 43h before anyone noticed.

`sweep_abandoned_capture_containers()` cleans those up at the START of the next
session -- but it can only see what it can PROVE it owns and PROVE is
abandoned, which means a container is invisible to it unless it carries both
`CAPTURE_LABEL` and `CAPTURE_PID_LABEL`. A new host-daemon creation site that
forgets the pid label is therefore not merely untidy: it is a permanent leak
the sweep is structurally unable to reach, and it looks completely reasonable
at the call site.

Behaviour is covered where behaviour lives (tests/test_capture_daemon_leak.py,
against the real daemon, including an actually-SIGKILLed session). What no
behavioural test can cover is the site nobody has written yet, so this pins it
the way tests/test_one_way_in.py pins the single launch entry point.

Every guard here is meta-tested: the shipped source passes, an unowned site is
caught, and a would-be-missed variant a naive matcher would let through.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

TESTS = Path(__file__).resolve().parent

# Sites that create on the host daemon WITHOUT the pid label, on purpose: they
# are the sweep's own negative cases -- a container it must refuse to touch
# because ownership is unprovable. A RATCHET: this may shrink, never grow.
DELIBERATELY_UNOWNED = {
    ("test_capture_daemon_leak.py", "test_a_container_with_no_pid_label_is_left_alone"),
    ("test_capture_daemon_leak.py", "test_a_foreign_container_is_never_a_candidate"),
}


def _is_docker_run(node: ast.Call) -> bool:
    """A `_docker("run", ...)` call, however the module is addressed."""
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    if name != "_docker":
        return False
    first = node.args[0] if node.args else None
    return isinstance(first, ast.Constant) and first.value == "run"


def _targets_the_host_daemon(node: ast.Call) -> bool:
    """No `host=` means the LOCAL daemon -- `_docker` pops DOCKER_HOST then.

    An explicit `host=None` means the same thing and is deliberately included:
    a matcher that only looked for the ABSENCE of the keyword would wave it
    through, which is the would-be-missed case below.
    """
    for kw in node.keywords:
        if kw.arg == "host":
            return isinstance(kw.value, ast.Constant) and kw.value.value is None
        if kw.arg is None:
            return False  # **kwargs: unverifiable, so not claimed as a host call
    return True


def _carries(node: ast.Call, label: str) -> bool:
    return any(label in ast.dump(a) for a in node.args)


def unowned_host_daemon_sites(source: str) -> list[tuple[int, str]]:
    """(line, enclosing function) for host-daemon creations missing the pid label."""
    tree = ast.parse(source)
    enclosing: dict[int, str] = {}
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for inner in ast.walk(fn):
                if isinstance(inner, ast.Call):
                    enclosing.setdefault(inner.lineno, fn.name)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_docker_run(node):
            continue
        if not _targets_the_host_daemon(node):
            continue
        if _carries(node, "CAPTURE_PID_LABEL"):
            continue
        found.append((node.lineno, enclosing.get(node.lineno, "<module>")))
    return found


class TestEveryHostDaemonContainerIsSweepable:
    def test_the_shipped_test_tree_leaves_nothing_the_sweep_cannot_reach(self):
        offenders = []
        for path in sorted(TESTS.glob("*.py")):
            for line, fn in unowned_host_daemon_sites(path.read_text()):
                if (path.name, fn) in DELIBERATELY_UNOWNED:
                    continue
                offenders.append(f"{path.name}:{line} (in {fn})")

        assert offenders == [], (
            f"{offenders} create a container on THIS MACHINE'S daemon without "
            f"CAPTURE_PID_LABEL. The only cleanup for a host-daemon container is a "
            f"`finally` that SIGKILL skips, and sweep_abandoned_capture_containers() "
            f"cannot see a container whose creator it cannot prove is gone -- so this "
            f"is a permanent leak, not a tidiness issue (cassini-0sy)."
        )

    def test_the_allowlist_only_names_sites_that_still_exist(self):
        """A ratchet entry outliving its site silently widens the guard."""
        for filename, fn in DELIBERATELY_UNOWNED:
            source = (TESTS / filename).read_text()
            names = {n.name for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef)}
            assert fn in names, f"{filename}::{fn} is allowlisted but no longer exists"


class TestTheGuardItselfCatchesWhatItClaimsTo:
    def test_a_host_daemon_creation_without_the_pid_label_is_caught(self):
        bypass = textwrap.dedent("""
            def helper(session):
                _docker("run", "-d", "--name", "x", "--label", f"{CAPTURE_LABEL}={session}", "alpine")
        """)

        assert unowned_host_daemon_sites(bypass) == [(3, "helper")]

    def test_a_properly_stamped_creation_is_not_caught(self):
        good = textwrap.dedent("""
            def helper(session):
                _docker("run", "-d", "--label", f"{CAPTURE_PID_LABEL}={os.getpid()}", "alpine")
        """)

        assert unowned_host_daemon_sites(good) == []

    def test_a_dind_scoped_creation_is_not_caught(self):
        """Containers inside a per-session dind daemon need no pid label: the
        daemon's own destruction takes them, and teardown_world takes them
        again. Claiming those would make the guard noise and get it deleted."""
        inside = textwrap.dedent("""
            def helper(host, session):
                _docker("run", "-d", "--name", "x", "alpine", host=host)
        """)

        assert unowned_host_daemon_sites(inside) == []

    def test_an_explicit_host_none_is_still_a_host_daemon_call(self):
        """Would-be-missed. `host=None` is exactly as local as omitting it --
        `_docker` pops DOCKER_HOST in both cases -- but a guard written as
        "does it mention host=?" waves it straight through, and the resulting
        leak is invisible to the sweep forever."""
        sneaky = textwrap.dedent("""
            def helper(session):
                _docker("run", "-d", "--name", "x", "alpine", host=None)
        """)

        assert unowned_host_daemon_sites(sneaky) == [(3, "helper")]

    def test_an_aliased_module_call_is_still_caught(self):
        """The harness is reached as `capture._docker` from test modules and as
        a bare `_docker` inside capture.py itself. Matching the attribute text
        would miss one of the two."""
        aliased = textwrap.dedent("""
            def helper(session):
                capture._docker("run", "-d", "--name", "x", "alpine")
        """)

        assert unowned_host_daemon_sites(aliased) == [(3, "helper")]
