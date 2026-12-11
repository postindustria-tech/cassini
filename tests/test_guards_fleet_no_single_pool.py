"""No fleet code reads "the pool" or "the provider" (cassini-9rx5.18).

Pools became an ordered list, each served by its own provider: Hetzner
first, then AWS spot, then AWS on-demand. Before that, the configuration,
the snapshot, and every command assumed one: `FleetConfig.pool`,
`FleetStatus.pool` and `pool_error`, and `service.default_provider()`,
which only ever returned Hetzner. Code written against those names would
quietly serve the first pool and ignore the rest, the one failure the
fallback exists to prevent. The behaviour is pinned by
tests/test_fleet_pools.py; this guard keeps the single-pool names from
coming back.

AST, not text: docstrings may still tell the history.
"""

from __future__ import annotations

import ast
from dataclasses import fields

from tests.package_scan import modules, rel

# The attributes and functions that meant "the one pool" or "the one provider".
_BANNED = frozenset({"pool_error", "default_provider"})


def _offences(source: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr in _BANNED:
            found.append(f"{node.lineno}: .{node.attr}")
        elif isinstance(node, ast.Name) and node.id in _BANNED:
            found.append(f"{node.lineno}: {node.id}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in _BANNED:
            found.append(f"{node.lineno}: def {node.name}")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"getattr", "setattr", "hasattr"}
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in _BANNED
        ):
            found.append(f"{node.lineno}: {node.func.id}(..., {node.args[1].value!r})")
    return found


def test_no_module_reads_a_single_pool_or_a_single_provider():
    offenders = [f"{rel(path)}:{offence}" for path in modules() for offence in _offences(path.read_text())]
    assert not offenders, "read FleetStatus.pool_errors and the context's providers(pool) instead:\n  " + "\n  ".join(
        offenders
    )


def test_the_configuration_and_the_snapshot_hold_a_list_of_pools():
    from cassini.fleet import config, service

    for cls in (config.FleetConfig, service.FleetStatus):
        names = {f.name for f in fields(cls)}
        assert "pools" in names and "pool" not in names, cls.__name__


def test_the_guard_catches_the_single_pool_names():
    """Positive: the forms the code had before pools were a list."""
    old = (
        "if fleet.pool_error is not None:\n"
        "    provider = service.default_provider()\n"
        "provider = default_provider()\n"
        "def default_provider():\n"
        "    pass\n"
    )
    assert len(_offences(old)) == 4


def test_the_guard_passes_the_pool_list():
    """Negative: the forms that replaced them."""
    new = "errors = fleet.pool_errors\nprovider = fleet.context.providers(pool)\nname = view.machine.pool\n"
    assert _offences(new) == []


def test_the_guard_catches_a_name_spelled_as_a_string():
    """Would-be-missed: an attribute read by name, which no Attribute node shows."""
    assert len(_offences("error = getattr(fleet, 'pool_error', None)\n")) == 1
