"""A waiting run's "is my server on its way" never reads the assessed state (cassini-9rx5.46).

`policy.on_its_way` decides whether `cassini run`'s wait creates another
server (policy.grow_step asks it; it was `service._coming` until
cassini-2i57.4 gave the grow step one owner). It reads two facts of a
server the wait created: whether the look read it completely, and how long
ago the provider created it. domain.created_facts builds those facts from
the look's reading, and the placement use case's _created_facts
(fleet/placement.py, cassini-2i57.11) hands it every server the wait
created. None of them may read `MachineView.state`: domain.assess calls
an incomplete reading of a server carrying cassini.seen-at `unreachable`,
not `provisioning`, whatever its age, because that is the rule reconcile
deletes by. A wait that read the state bought a second server whenever the
controller had read its first one completely and its own next reading came
back incomplete (live burst, 2026-11-23).

The behavior is pinned by tests/test_fleet_burst.py
(TestAServerItCreatedIsWaitedForThroughItsProvisioningWindow) through
`cassini run`. AST, not regex: no spelling slips past it.
"""

from __future__ import annotations

import ast

from tests.package_scan import PKG

# (module, function): what decides whether the wait's own server is on its way.
_GUARDED = (
    ("fleet/domain.py", "created_facts"),
    ("fleet/policy.py", "on_its_way"),
    ("fleet/policy.py", "grow_step"),
    ("fleet/placement.py", "_created_facts"),
)
# What reading the assessed state looks like.
_STATE_NAMES = frozenset({"state", "PROVISIONING", "UNREACHABLE"})


def _state_reads(source: str, functions: tuple[str, ...]) -> list[tuple[str, int, str]]:
    """(function, line, what) for each read of the assessed state inside `functions`."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.FunctionDef) and node.name in functions):
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Attribute) and inner.attr in _STATE_NAMES:
                found.append((node.name, inner.lineno, ast.unparse(inner)))
            elif isinstance(inner, ast.Name) and inner.id in _STATE_NAMES:
                found.append((node.name, inner.lineno, inner.id))
            elif (
                isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Name)
                and inner.func.id == "getattr"
                and any(isinstance(a, ast.Constant) and a.value in _STATE_NAMES for a in inner.args)
            ):
                found.append((node.name, inner.lineno, ast.unparse(inner)))
    return sorted(found)


def _defined(module: str) -> dict[str, ast.FunctionDef]:
    tree = ast.parse((PKG / module).read_text())
    return {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}


def test_the_wait_never_reads_the_assessed_state_to_decide_its_server_is_coming():
    offenders = [
        f"{module}:{line} {what} in {function}"
        for module, guarded in _GUARDED
        for function, line, what in _state_reads((PKG / module).read_text(), (guarded,))
    ]
    assert not offenders, (
        "a server this wait created is on its way by its reading's completeness and its creation time, never by "
        "the state domain.assess derives (seen-at makes an incomplete reading 'unreachable' inside the window, "
        f"cassini-9rx5.46): {offenders}"
    )


def test_the_guarded_functions_still_exist_and_the_wait_calls_them():
    """Not vacuous: the placement use case asks policy.grow_step, handing it
    the facts the guarded builder makes. Read from the module, not from one
    named function of it, so a helper the wait is split into keeps the guard
    (the review's TQ-08)."""
    for module, name in _GUARDED:
        assert name in _defined(module), f"{module} {name} is gone; point this guard at what decides 'on its way' now"
    tree = ast.parse((PKG / "fleet/placement.py").read_text())
    steps = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and ast.unparse(n.func) == "policy.grow_step"]
    assert steps, "fleet/placement.py no longer asks policy.grow_step what a look does"
    handed = {ast.unparse(arg.func) for step in steps for arg in step.args[:1] if isinstance(arg, ast.Call)}
    assert "_created_facts" in handed, "fleet/placement.py no longer hands grow_step the servers its wait created"
    grow = _defined("fleet/policy.py")["grow_step"]
    assert "on_its_way" in {ast.unparse(n.func) for n in ast.walk(grow) if isinstance(n, ast.Call)}


# --- meta-tests -------------------------------------------------------------


def test_meta_a_state_comparison_is_caught():
    source = """
def created_facts(name, pool, created, view, listed_at):
    if view.state is domain.State.PROVISIONING:
        return None
    return policy.CreatedFacts(name, None, 0, None, False, False)
"""
    whats = [what for _f, _l, what in _state_reads(source, ("created_facts",))]
    assert "view.state" in whats and "domain.State.PROVISIONING" in whats, whats


def test_meta_a_bare_imported_state_name_and_a_getattr_are_caught():
    """Would-be-missed forms: `UNREACHABLE` imported bare, and the state read
    through getattr rather than an attribute."""
    source = """
def on_its_way(server, now):
    return getattr(server, "state") != UNREACHABLE
"""
    whats = [what for _f, _l, what in _state_reads(source, ("on_its_way",))]
    assert "UNREACHABLE" in whats and any(w.startswith("getattr(") for w in whats), whats


def test_meta_completeness_and_creation_time_pass():
    source = """
def on_its_way(server, now):
    if server.listed_at is not None and (server.complete or server.reclaimed):
        return False
    return within_provisioning(server.created_at, server.provision_s, now)
"""
    assert _state_reads(source, ("on_its_way",)) == []


def test_meta_a_state_read_outside_the_guarded_functions_is_not_flagged():
    source = """
def _describe(view):
    return view.state.value
"""
    assert _state_reads(source, ("on_its_way",)) == []
