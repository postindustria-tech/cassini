"""Whether this process is on a machine is asked of `runtime.on_host()`, never of `host()` (cassini-2i57.35).

`runtime.run_remote()` ran a named machine's command as a local `bash -c`
when `on_workload_host() and target == host()`. Placement pins `host()` to the
machine it chose (main._pin_host), so on the workload host the hand-back of a
reservation on spot-1 compared spot-1 with a host() that now said spot-1, and
ran on the workload host's own box: spot-1's reservation stayed until its TTL.
host() names the machine the process addresses, which cassini can change;
whether the process is ON a machine is `runtime.on_host()`, which compares
with the host the caller addressed (`runtime.callers_host()`).

The rule, AST over every module in cassini/ (tests/package_scan.py): no
function that calls `on_workload_host()` also compares anything, by `==`,
`!=`, `is` or `is not`, with a call of `host()` (bare or `runtime.host()`)
or `_machine(None)`, run_remote's own spelling of host(). The CLI behaviour
is tests/test_fleet_slot_reservations.py's TestAHandBackReachesTheMachineThatTookIt;
this keeps the comparison from coming back beside it.

The second rule (cassini-2i57.43): `on_workload_host()` alone does not decide
whether this process is on the machine `host()` names either. It answers where
this process runs, and that is a different question once cassini has pinned
`host()`. The sync's rsync, the daemon address and every shell command with no
host named asked it alone, so a full run started on the workload host and placed
on another machine synced and launched on the workload host. They ask
`runtime.on_host(host())` now, and the run's results pull joined them
(cassini-2i57.48): `pull_reports`' dest==root self-copy guard and `mark_pulled`
ask it too, and their two rows left ASKS_WHERE_THIS_PROCESS_RUNS with that fix.
A function may call `on_workload_host()` only if ASKS_WHERE_THIS_PROCESS_RUNS
lists it, by module and name, with the reason its question is about this
process or about a command that never pins a host. The CLI behaviour is
tests/test_fleet_slot_reservations.py's TestAPlacedRunSyncsAndLaunchesOnItsMachine,
and the results pull's is tests/test_a_placed_runs_results_are_pulled_from_its_machine.py.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel


def _calls(node: ast.AST, name: str) -> bool:
    """`node` is a call of `name`, bare or as an attribute (`runtime.name()`)."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return (isinstance(func, ast.Name) and func.id == name) or (isinstance(func, ast.Attribute) and func.attr == name)


def _reads_host(node: ast.AST) -> bool:
    """`host()`, `runtime.host()`, or `_machine(None)`."""
    if _calls(node, "host") and not node.args and not node.keywords:  # type: ignore[attr-defined]
        return True
    return (
        _calls(node, "_machine")
        and len(node.args) == 1  # type: ignore[attr-defined]
        and isinstance(node.args[0], ast.Constant)  # type: ignore[attr-defined]
        and node.args[0].value is None  # type: ignore[attr-defined]
    )


_EQUALITY = (ast.Eq, ast.NotEq, ast.Is, ast.IsNot)


def _offences(source: str) -> list[tuple[str, int]]:
    """(function, line) of each comparison with host() inside a function
    that also asks on_workload_host()."""
    found: list[tuple[str, int]] = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        body = list(ast.walk(fn))
        if not any(_calls(node, "on_workload_host") for node in body):
            continue
        for node in body:
            if not isinstance(node, ast.Compare) or not any(isinstance(op, _EQUALITY) for op in node.ops):
                continue
            if any(_reads_host(side) for side in (node.left, *node.comparators)):
                found.append((fn.name, node.lineno))
    return found


def _scan(root: Path = PKG) -> list[str]:
    return [f"{rel(path, root)}:{line} in {fn}()" for path in modules(root) for fn, line in _offences(path.read_text())]


def test_no_function_decides_locality_by_comparing_with_host():
    offenders = _scan()
    assert not offenders, (
        f"{offenders}: whether this process is on a machine is runtime.on_host(machine), which compares "
        "with the host the caller addressed. host() is the host cassini may have pinned for the process, "
        "the machine placement chose, so comparing with it sends a command for that machine to a local "
        "`bash -c` on the workload host (cassini-2i57.35)."
    )


def test_the_scan_reads_the_functions_that_ask_on_workload_host():
    """Non-vacuity: runtime.py has functions that ask on_workload_host(),
    on_host and _deliberate_daemon_override among them, so the rule is about
    code that exists. run_remote was one until cassini-2i57.43: it asks
    on_host() of every machine now, the one host() names included."""
    tree = ast.parse((PKG / "runtime.py").read_text())
    asking = {
        fn.name
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef) and any(_calls(node, "on_workload_host") for node in ast.walk(fn))
    }
    assert {"on_host", "_deliberate_daemon_override"} <= asking, asking


def _found(source: str) -> list[tuple[str, int]]:
    return _offences(textwrap.dedent(source))


def test_the_detector_sees_the_comparison_that_shipped_and_its_variants():
    assert _found("""
        def shipped(host=None):
            target = _machine(host)
            local = on_workload_host() and target == _machine(None)
        def attribute(alias):
            return runtime.on_workload_host() and runtime.host() == alias
        def nested(alias):
            if on_workload_host():
                if alias != host():
                    return False
            return True
        def reversed_and_is(alias):
            return host() is alias and on_workload_host()
    """) == [("shipped", 4), ("attribute", 6), ("nested", 9), ("reversed_and_is", 13)]


def test_the_detector_passes_on_host_and_comparisons_that_decide_no_locality():
    assert (
        _found("""
        def asked(host=None):
            return on_workload_host() if host is None else on_host(host)
        def on_host(alias):
            return on_workload_host() and alias == callers_host()
        def warns(named):
            if named.host != host():
                return "HOST CHANGED"
        def names(alias):
            where = "locally" if on_workload_host() else f"over ssh to {host()}"
            return where, alias == "worker-a-vm"
    """)
        == []
    )


def test_the_scan_reads_subpackages(tmp_path):
    """An offence planted under cassini/fleet/ is found and named by its
    subpackage path."""
    source = "def local(alias):\n    return on_workload_host() and alias == host()\n"
    root = plant(tmp_path, {"runtime.py": "def on_host(alias):\n    return alias\n", "fleet/probe.py": source})
    assert _scan(root) == ["fleet/probe.py:2 in local()"]


# --- The second rule: on_workload_host() is asked only where it is the question (cassini-2i57.43)

# Each function that may call on_workload_host(), by (module, function), and
# why its question is where this process runs, not whether host() is this
# machine. Keyed by name, not line, so an edit above a call moves nothing.
# Every other function asks runtime.on_host(host()) of the machine it addresses.
ASKS_WHERE_THIS_PROCESS_RUNS = {
    ("runtime.py", "on_host"): "the definition: on the workload host, and the alias is the caller's host",
    ("runtime.py", "_deliberate_daemon_override"): (
        "an ambient ssh:// DOCKER_HOST on the workload host is a hop it inherited, whatever host() is since"
    ),
    ("runtime.py", "_cli_transport_is_pinned_to_host"): (
        "answers as on_host(host()) would: on the workload host the override it reads is never ssh://"
    ),
    ("sidecar.py", "ensure_sidecar"): "runs in a supervisor or a capture session, where no host is ever pinned",
    ("sync.py", "describe_target"): "the banner of cassini sync, a command that never pins a host",
    ("main.py", "test"): "cassini test never pins a host (no placement, no launch record)",
    ("main.py", "sync"): "cassini sync never pins a host",
    ("main.py", "cap"): "cassini cap never pins a host",
}


def _askers(source: str) -> list[tuple[str, int]]:
    """(function, line) of each call of on_workload_host(), named by the
    innermost function it is written in; "<module>" outside any."""
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, fn: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                visit(child, child.name)
                continue
            if _calls(child, "on_workload_host"):
                found.append((fn, child.lineno))
            visit(child, fn)

    visit(ast.parse(source), "<module>")
    return found


def _unlisted(root: Path = PKG) -> list[str]:
    return [
        f"{rel(path, root)}:{line} in {fn}()"
        for path in modules(root)
        for fn, line in _askers(path.read_text())
        if (rel(path, root), fn) not in ASKS_WHERE_THIS_PROCESS_RUNS
    ]


def test_a_transport_asks_on_host_of_the_machine_it_addresses():
    unlisted = _unlisted()
    assert not unlisted, (
        f"{unlisted}: on_workload_host() says where this process runs, not whether it is on the machine "
        "host() names, and cassini pins host() to the machine placement or a launch record chose. Ask "
        "runtime.on_host(host()) of the machine the call addresses (cassini-2i57.43: the sync and the launch "
        "of a run placed elsewhere from the workload host ran on the workload host). If the question really "
        "is where this process runs, list the function in ASKS_WHERE_THIS_PROCESS_RUNS with the reason."
    )


def test_the_list_only_shrinks():
    """A listed function that no longer calls on_workload_host() is a stale
    entry, and a stale entry would exempt the next call written there."""
    asking = {(rel(path), fn) for path in modules() for fn, _ in _askers(path.read_text())}
    stale = sorted(set(ASKS_WHERE_THIS_PROCESS_RUNS) - asking)
    assert not stale, f"{stale} no longer call on_workload_host(): remove them from ASKS_WHERE_THIS_PROCESS_RUNS"


def test_the_rule_finds_a_transport_that_asks_on_workload_host_alone(tmp_path):
    """The shape that shipped, a nested function, and a listed name in another
    module: fleet/runtime.py's on_host is not runtime.py's."""
    root = plant(
        tmp_path,
        {
            "sync.py": (
                "def _transport(local, remote):\n    if runtime.on_workload_host():\n        return [local, remote]\n"
            ),
            "fleet/probe.py": (
                "def reach(alias):\n    def inner():\n        return on_workload_host()\n    return inner\n"
            ),
            "fleet/runtime.py": "def on_host(alias):\n    return on_workload_host()\n",
        },
    )
    assert _unlisted(root) == [
        "fleet/probe.py:3 in inner()",
        "fleet/runtime.py:2 in on_host()",
        "sync.py:2 in _transport()",
    ]


def test_the_rule_passes_on_host_and_the_listed_questions(tmp_path):
    root = plant(
        tmp_path,
        {
            "sync.py": (
                "def _transport(local, remote):\n"
                "    if runtime.on_host(runtime.host()):\n"
                "        return [local, remote]\n"
            ),
            "runtime.py": "def on_host(alias):\n    return on_workload_host() and alias == callers_host()\n",
            "sidecar.py": "def ensure_sidecar(base):\n    return base if runtime.on_workload_host() else None\n",
        },
    )
    assert _unlisted(root) == []
