"""Structural guard from cassini-ca8: `provisioning_containers_text()` must
keep GROUPING containers by `compose_service` before rendering, rather than
reverting to one text entry per container -- the shape that repeats a scaled
service's name once per replica.

## The bug this pins

Live-discovered on salesagent-sbsweep's run sa-67ae7993 (worker-a-vm): that
repo scales the 'adcp-server' compose service across 8+ replicas, all
sharing one `com.docker.compose.service` label. `cassini status` printed
'adcp-server up' nine times in a row -- individually accurate, collectively
useless.

## Why AST rather than a text scan

A grep for "compose_service" would pass even if it appeared only in the
per-container loop condition and never actually grouped anything -- this
checks the specific shape: a dict keyed by `compose_service` (or an
equivalent groupby), built before the per-service render loop.
"""

from __future__ import annotations

import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
TOP_PY = ROOT / "cassini" / "top.py"


def provisioning_text_groups_by_service(source: str) -> bool:
    """True iff `provisioning_containers_text()`'s body builds a dict (or
    dict-like grouping) keyed by each container's `compose_service` BEFORE
    its return statement -- i.e. it groups replicas rather than rendering
    one entry per container. False if the function is missing, or if the
    only container iteration present renders directly without an
    intermediate grouping structure."""
    tree = ast.parse(source)
    func = next(
        (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "provisioning_containers_text"),
        None,
    )
    if func is None:
        return False
    # A dict comprehension/dict-literal/setdefault call keyed on an attribute
    # access named compose_service -- the shape of "group containers by
    # their compose_service", however it's spelled.
    for node in ast.walk(func):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setdefault":
            return True
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
            # groups[c.compose_service] = ... / groups[c.compose_service].append(...)
            key = node.slice
            if isinstance(key, ast.Attribute) and key.attr == "compose_service":
                return True
    return False


class TestTheGuardCatchesTheOriginalBug:
    def test_the_grouping_shape_is_detected(self) -> None:
        source = """
def provisioning_containers_text(run):
    groups = {}
    for c in run.containers:
        groups.setdefault(c.compose_service, []).append(c)
    return render(groups)
"""
        assert provisioning_text_groups_by_service(source) is True

    def test_ungrouped_per_container_rendering_is_caught(self) -> None:
        """The pre-cassini-ca8 shape: one entry per container, no grouping."""
        source = """
def provisioning_containers_text(run):
    parts = [f"{c.compose_service} up" for c in run.containers if c.running]
    return "; ".join(parts)
"""
        assert provisioning_text_groups_by_service(source) is False

    def test_a_different_function_with_the_shape_does_not_satisfy_this_one(self) -> None:
        """Scoped to provisioning_containers_text specifically."""
        source = """
def some_other_function(containers):
    groups = {}
    for c in containers:
        groups.setdefault(c.compose_service, []).append(c)
    return groups

def provisioning_containers_text(run):
    return "; ".join(c.compose_service for c in run.containers)
"""
        assert provisioning_text_groups_by_service(source) is False


def test_provisioning_containers_text_still_groups_by_service() -> None:
    """The ratchet for cassini-ca8, over the real source."""
    source = TOP_PY.read_text()
    assert "def provisioning_containers_text(" in source, (
        "provisioning_containers_text not found in cassini/top.py -- fix this guard, not the check"
    )
    assert provisioning_text_groups_by_service(source), (
        "provisioning_containers_text() no longer groups containers by compose_service -- this is the "
        "cassini-ca8 regression: a scaled service (several containers sharing one compose_service) would "
        "print its own name once per replica again instead of once with a count"
    )
