"""The fleet's ssh file is written from a listing before the probe reads it (cassini-9rx5.36).

The probe reaches a temporary server by its alias, `fleet-<name>`, which
only ~/.ssh/cassini-fleet.conf defines. inventory.status() (and its
delegate service.status()) lists every pool and then reads every machine in
one call, so a caller that writes the file
only after status() returns probes a server listed for the first time
through an alias that does not exist yet: it reads unreachable. `cassini
run --fleet-wait 0` and `--attach-if-running` look once, and missed a ready
server that way. status() and place() take `on_listed`, run between the
listing and the probe; this guard keeps every caller of the two passing it.
`cassini run`'s placement use case (fleet/placement.py, cassini-2i57.11)
passes it on every look of its wait.

A caller that cannot reach a server is exempt by form: status() handed a
probe that reads nothing (`probe=_Unprobed()`). No caller is exempt by
name: the `cassini fleet` commands (status, reconcile, up, kill) pass
`on_listed` too since cassini-9rx5.28, through reconcile's entry points.
The behavior is pinned by tests/test_fleet_burst.py for `cassini run` and
tests/test_fleet_deletion_safety.py for the fleet commands, whose probes
resolve `fleet-<name>` only through the test's own ssh file.
"""

from __future__ import annotations

import ast

from tests.package_scan import PKG, modules, rel

# The calls that list the fleet and read its machines, and the names the
# modules defining them are imported as: the service, and since
# cassini-2i57.5 the read side, inventory.py, whose status() reconcile calls.
_LIST_AND_PROBE = {"status", "place"}
_SERVICE_NAMES = {"service", "fleet_service", "inventory"}
_SERVICE_MODULES = {"fleet/service.py", "fleet/inventory.py"}

# (module, enclosing function): callers that still write the ssh file after
# their probe, each reading a server another machine created as unreachable
# until the next listing writes its alias. None since cassini-9rx5.28; an
# entry added here must be removed once its caller passes on_listed.
_STILL_WRITE_AFTER: set[tuple[str, str]] = set()


def _is_list_and_probe(node: ast.expr, in_service: bool) -> bool:
    if isinstance(node, ast.Attribute):
        return node.attr in _LIST_AND_PROBE and isinstance(node.value, ast.Name) and node.value.id in _SERVICE_NAMES
    return in_service and isinstance(node, ast.Name) and node.id in _LIST_AND_PROBE


def _reads_nothing(call: ast.Call) -> bool:
    """status(probe=_Unprobed()): a listing that reaches no server."""
    return any(
        kw.arg == "probe"
        and isinstance(kw.value, ast.Call)
        and isinstance(kw.value.func, ast.Name)
        and kw.value.func.id == "_Unprobed"
        for kw in call.keywords
    )


def _offences(source: str, in_service: bool = False) -> list[tuple[str, int, str]]:
    """(enclosing function, line, what) for each call of the two without
    `on_listed`, and each reference to one handed on as a value, which no
    caller can then pass `on_listed` to."""
    tree = ast.parse(source)
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    def enclosing(node: ast.AST) -> str:
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node.name
        return "<module>"

    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_list_and_probe(node.func, in_service):
            if not any(kw.arg == "on_listed" for kw in node.keywords) and not _reads_nothing(node):
                found.append((enclosing(node), node.lineno, f"{ast.unparse(node.func)}() without on_listed"))
        elif isinstance(node, (ast.Attribute, ast.Name)) and _is_list_and_probe(node, in_service):
            parent = parents.get(node)
            called = isinstance(parent, ast.Call) and parent.func is node
            is_definition_target = isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load)
            if not called and not is_definition_target:
                found.append((enclosing(node), node.lineno, f"{ast.unparse(node)} handed on as a value"))
    return sorted(found, key=lambda offence: offence[1])


def test_every_listing_writes_the_ssh_file_before_its_probe():
    offenders = []
    for path in modules():
        module = rel(path)
        for function, line, what in _offences(path.read_text(), in_service=module in _SERVICE_MODULES):
            if (module, function) not in _STILL_WRITE_AFTER:
                offenders.append(f"{module}:{line} in {function}: {what}")
    assert not offenders, (
        "pass on_listed= (write the fleet's ssh file from the listing, before any machine is read):\n  "
        + "\n  ".join(offenders)
    )


def test_every_exemption_is_still_needed():
    """An exempt caller that now passes on_listed leaves its entry stale."""
    still = set()
    for module, _ in _STILL_WRITE_AFTER:
        path = PKG / module
        still |= {(module, f) for f, _, _ in _offences(path.read_text(), in_service=module in _SERVICE_MODULES)}
    assert still >= _STILL_WRITE_AFTER, f"no longer needed, remove: {sorted(_STILL_WRITE_AFTER - still)}"


def test_the_guard_catches_a_listing_that_probes_before_any_write():
    """Positive, including what a narrower check would miss: the bare call
    inside the service, the main.py import name, the read side's own
    status() that reconcile calls (cassini-2i57.5), and the function handed
    on as a value."""
    caught = (
        "def a():\n    fleet_service.place(wid=wid, mem_gb=mem_gb)\n"
        "def b():\n    service.place(wid=wid, claim=claim, context=ctx)\n"
        "def c():\n    run(service.status)\n"
        "def d():\n    service.status(probe=CassiniProbe())\n"
        "def e():\n    inventory.status(ctx, now=now)\n"
    )
    assert [(f, what) for f, _, what in _offences(caught)] == [
        ("a", "fleet_service.place() without on_listed"),
        ("b", "service.place() without on_listed"),
        ("c", "service.status handed on as a value"),
        ("d", "service.status() without on_listed"),
        ("e", "inventory.status() without on_listed"),
    ]
    assert [f for f, _, _ in _offences("def place():\n    return status(now=now)\n", in_service=True)] == ["place"]


def test_the_guard_passes_a_write_before_the_probe_and_a_listing_that_reaches_nothing():
    """Negative: on_listed given, a probe that reads nothing, the same names
    on another object, and a bare `status(` outside the service."""
    passed = (
        "fleet_service.place(wid=wid, on_listed=ssh.listed)\n"
        "service.status(probe=_Unprobed())\n"
        "placement.status.pools\n"
        "view.place(x)\n"
        "status(x)\n"
        '"""service.status() lists and probes."""\n'
    )
    assert _offences(passed) == []
    assert _offences("def status(*, on_listed=None):\n    return 1\n", in_service=True) == []
