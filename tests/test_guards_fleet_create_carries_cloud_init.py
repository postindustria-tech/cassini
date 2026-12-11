"""Every fleet server is asked for with its cloud-init (cassini-9rx5.21).

A server created without user_data never joins the tailnet, and its
firewall lets nothing else in (cassini-9rx5.11): it bills and serves no run.
`reconcile._request` once built its request that way. The behaviour is
pinned through the CLI by tests/test_fleet_server_creation.py; this guard
keeps a new create path from building a `ServerRequest` without
`user_data=`, unless the allowlist below says where it gets it instead.

AST, not text: a docstring may name ServerRequest freely.
"""

from __future__ import annotations

import ast

from tests.package_scan import modules, rel

# (module, enclosing function) -> why its ServerRequest needs no user_data=.
ALLOWLIST = {
    ("fleet/bake.py", "plan"): (
        "the builder's request; bake() renders builder_user_data() at the create and passes "
        "replace(the_plan.builder, user_data=...), so a dry run's plan never reads the key file"
    ),
}


def _offences(source: str) -> list[tuple[str | None, int]]:
    """(enclosing function, line) of every ServerRequest(...) call without
    an explicit user_data= keyword."""
    found: list[tuple[str | None, int]] = []

    def visit(node: ast.AST, function: str | None) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
                continue
            if isinstance(child, ast.Call):
                func = child.func
                name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
                if name == "ServerRequest" and not any(k.arg == "user_data" for k in child.keywords):
                    found.append((function, child.lineno))
            visit(child, function)

    visit(ast.parse(source), None)
    return found


def _scan() -> dict[tuple[str, str | None], list[int]]:
    sites: dict[tuple[str, str | None], list[int]] = {}
    for path in modules():
        for function, line in _offences(path.read_text()):
            sites.setdefault((rel(path), function), []).append(line)
    return sites


def test_every_server_request_carries_its_cloud_init():
    offenders = {site: lines for site, lines in _scan().items() if site not in ALLOWLIST}
    assert not offenders, (
        "a ServerRequest without user_data= creates a server that never joins the tailnet; pass "
        "user_data=service.user_data(pool, name), or allowlist the site with where it gets it:\n  "
        + "\n  ".join(f"{module}:{lines} in {function}()" for (module, function), lines in offenders.items())
    )


def test_the_allowlist_only_names_sites_that_still_exist():
    """An entry whose site was fixed or moved goes, so the list only shrinks."""
    stale = set(ALLOWLIST) - set(_scan())
    assert not stale, f"no longer a ServerRequest without user_data=; drop from ALLOWLIST: {sorted(stale)}"


def test_the_guard_catches_a_request_without_user_data():
    """Positive: the shape reconcile._request had before cassini-9rx5.21."""
    before = (
        "def _request(pool, name, now):\n"
        "    return ServerRequest(name=name, server_types=pool.server_types, labels={})\n"
    )
    assert _offences(before) == [("_request", 2)]


def test_the_guard_passes_a_request_with_user_data():
    """Negative: the shape it has now."""
    after = (
        "def _request(pool, name, now):\n    return ServerRequest(name=name, user_data=service.user_data(pool, name))\n"
    )
    assert _offences(after) == []


def test_the_guard_catches_a_request_built_through_its_module():
    """Would-be-missed: `domain.ServerRequest(...)` is an Attribute call, not a Name."""
    assert _offences("request = domain.ServerRequest(name='burst-1')\n") == [(None, 1)]
