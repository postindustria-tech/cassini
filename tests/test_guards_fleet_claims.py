"""Every fleet placement and scale-up reads the waiting run's claim, and only a create writes one (cassini-9rx5.34).

A server `cassini run` creates for its wait carries `cassini.claimed-by`
(domain.CLAIM_LABEL). A second run waiting at the same time must neither
count that server as capacity on its way (policy.scale_up) nor place on it
(domain.place), or it queues behind the first run's server, the bug this
guard keeps fixed. Both take the asker's own claim: a call that drops it
reads every claim as another run's, or none at all.

The claim is identity, written once: in the create request
(reconcile._request) and nowhere else. A label write that added, moved, or
dropped it would make it a second, mutable record of who a server is for.

The behavior is pinned by tests/test_fleet_claims.py through `cassini run`
and `cassini fleet up`. AST, not regex: no spelling slips past it.
"""

from __future__ import annotations

import ast

from tests.package_scan import PKG, modules, rel

# (module, callee): calls that must hand on the asker's claim, and how many
# positional arguments carry it when it is not passed by keyword (None: by
# keyword only).
_MUST_PASS_CLAIM = {("domain", "place"): 4, ("policy", "scale_up"): None}

# Where CLAIM_LABEL may be named: the module that defines and derives it,
# and the create request that writes it.
_CLAIM_MODULE = "fleet/domain.py"
_CLAIM_WRITER = ("fleet/reconcile.py", "_request")


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _enclosing(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str | None:
    while node in parents:
        node = parents[node]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return node.name
    return None


def _claimless_calls(source: str) -> list[tuple[int, str]]:
    """(line, call) for each domain.place / policy.scale_up call that does
    not hand on a claim."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        owner = node.func.value
        if not isinstance(owner, ast.Name) or (owner.id, node.func.attr) not in _MUST_PASS_CLAIM:
            continue
        positional = _MUST_PASS_CLAIM[(owner.id, node.func.attr)]
        by_keyword = any(k.arg == "claim" for k in node.keywords)
        by_position = positional is not None and len(node.args) >= positional
        if not (by_keyword or by_position):
            found.append((node.lineno, ast.unparse(node.func)))
    return sorted(found)


def _claim_label_uses(source: str, rel: str) -> list[tuple[int, str | None]]:
    """(line, enclosing function) for each CLAIM_LABEL named outside its
    definition and the create request."""
    tree = ast.parse(source)
    parents = _parents(tree)
    found = []
    for node in ast.walk(tree):
        named = (isinstance(node, ast.Name) and node.id == "CLAIM_LABEL") or (
            isinstance(node, ast.Attribute) and node.attr == "CLAIM_LABEL"
        )
        imported = isinstance(node, ast.alias) and node.name == "CLAIM_LABEL"
        if not (named or imported):
            continue
        function = _enclosing(node, parents)
        if rel == _CLAIM_MODULE or imported or (rel, function) == _CLAIM_WRITER:
            continue
        found.append((getattr(node, "lineno", 0), function))
    return sorted(found, key=lambda use: use[0])


def _sources():
    for path in modules():
        yield rel(path), path.read_text()


def test_every_placement_and_scale_up_hands_on_the_claim():
    offenders = [f"{rel}:{line} {call}" for rel, source in _sources() for line, call in _claimless_calls(source)]
    assert not offenders, (
        "a placement or scale-up that drops the waiting run's claim queues one run behind another's server "
        f"(cassini-9rx5.34); pass claim=: {offenders}"
    )


def test_only_the_create_request_writes_the_claim():
    offenders = [
        f"{rel}:{line} in {function or '<module>'}"
        for rel, source in _sources()
        for line, function in _claim_label_uses(source, rel)
    ]
    assert not offenders, (
        "cassini.claimed-by is written once, in reconcile._request's create request, and derived in "
        f"fleet/domain.py; nothing else names it: {offenders}"
    )


def test_the_guarded_calls_still_exist():
    """The exemptions are not stale: each guarded call is still made, and
    the create request still writes the claim."""
    calls = set()
    for _rel, source in _sources():
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if isinstance(node.func.value, ast.Name):
                    calls.add((node.func.value.id, node.func.attr))
    assert set(_MUST_PASS_CLAIM) <= calls, set(_MUST_PASS_CLAIM) - calls
    request = (PKG / "fleet/reconcile.py").read_text()
    tree = ast.parse(request)
    [fn] = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_request"]
    assert any(isinstance(n, ast.Name) and n.id == "CLAIM_LABEL" for n in ast.walk(fn))


def test_the_guard_catches_a_call_without_the_claim_and_a_claim_written_elsewhere():
    dropped = """
def look(snapshot):
    return domain.place(snapshot.machines, 65.0, ["spot"])

def plan(pools):
    return policy.scale_up(pools=pools, free_slots=0, requested=1)
"""
    assert [call for _, call in _claimless_calls(dropped)] == ["domain.place", "policy.scale_up"]
    relabel = """
def _act(provider, server):
    _write_stamps(provider, server, pool, {CLAIM_LABEL: "sa-1.ab"})

def release(server):
    return {**server.labels, domain.CLAIM_LABEL: ""}
"""
    assert [function for _, function in _claim_label_uses(relabel, "fleet/reconcile.py")] == ["_act", "release"]
    assert _claim_label_uses(relabel, "main.py")


def test_the_guard_passes_a_call_with_the_claim_and_the_create_request():
    handed_on = """
def look(snapshot, claim):
    a = domain.place(snapshot.machines, 65.0, ["spot"], claim)
    b = domain.place(snapshot.machines, 65.0, ["spot"], claim=claim)
    return a, b, policy.scale_up(pools=(), free_slots=0, requested=1, claim=claim)

def unrelated(x):
    return x.place(1), service.place(wid="sa-1")
"""
    assert _claimless_calls(handed_on) == []
    create = """
from cassini.fleet.domain import CLAIM_LABEL

def _request(pool, name, now, claim=None):
    labels = {}
    if claim is not None:
        labels[CLAIM_LABEL] = claim
    return labels
"""
    assert _claim_label_uses(create, "fleet/reconcile.py") == []
    definition = """
CLAIM_LABEL = "cassini.claimed-by"

def claim_on(machine, live_runs, now):
    return machine.server.labels.get(CLAIM_LABEL)
"""
    assert _claim_label_uses(definition, "fleet/domain.py") == []
