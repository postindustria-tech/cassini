"""Structural guard from cassini-qf6: `top.rows()`'s "RUN" cell must keep
naming the wid (not a bare run_id prefix), and `status`/`fetch`/`kill`/
`follow` must keep resolving a caller-supplied id through `resolve_wid()`
-- the shape that lets a caller act on exactly what the RUN column shows.

## The bug this pins

top.rows() used to render 'RUN': (run.run_id or '-')[:8] -- a bare run_id
prefix. main.status()/kill()/fetch() key exclusively on wid, so a caller
reading only the RUN cell (live-confirmed: worktree salesagent-sbsweep's
run showed '733e7f18' there) could not act on what they saw -- pasting it
into `cassini status <that>` silently found nothing.

## Why AST rather than a text scan

A grep for "run.wid" would pass even if it appeared only in an unrelated
comment or a different cell (WORKTREE already references it). This checks
the specific shape: an f-string in rows()'s dict literal that formats BOTH
run.wid and run.run_id together, and that each of the four CLI commands
calls resolve_wid() on their id_ argument before using it.

## Through the one preamble, since cassini-2i57.6

The per-run commands no longer parse their id themselves: each calls
`main._per_run(id_)`, which resolves the wid through resolve_wid() before it
resolves the run's host, and tests/test_guards_per_run_commands_read_the_
launched_host.py forbids a command to call resolve_wid() beside it. So a
command passes here when it calls resolve_wid() itself or calls `_per_run()`,
and `_per_run()` itself must call resolve_wid().

## fetch is checked by identity, not by AST, since cassini-ngwr

`fetch` used to be an independent `def fetch(...)` that happened to be a
byte-identical copy of `status`'s body -- two definitions that could only
drift apart silently. cassini-ngwr replaced that with one implementation
registered under both command names (`fetch = app.command("fetch")(status)`),
so there is no second `def fetch(...)` left for `commands_resolve_wid()` to
find. Its safety no longer comes from re-deriving a resolve_wid() call in a
body of its own -- it comes from being status, checked below by object
identity (`main.fetch is main.status`) instead.
"""

from __future__ import annotations

import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
TOP_PY = ROOT / "cassini" / "top.py"
MAIN_PY = ROOT / "cassini" / "main.py"


def run_cell_names_the_wid(source: str) -> bool:
    """True iff `rows()`'s dict literal has a 'RUN' key whose value
    expression references BOTH `run.wid` and `run.run_id` (an f-string or
    equivalent combining them) -- not a bare run_id-only expression."""
    tree = ast.parse(source)
    func = next((n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "rows"), None)
    if func is None:
        return False

    def references(node: ast.AST, attr: str) -> bool:
        return any(isinstance(n, ast.Attribute) and n.attr == attr for n in ast.walk(node))

    for node in ast.walk(func):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value == "RUN":
                    return references(value, "wid") and references(value, "run_id")
    return False


def _calls(node: ast.AST, name: str) -> bool:
    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == name for n in ast.walk(node))


def commands_resolve_wid(source: str) -> bool:
    """True iff status(), kill(), and follow() each resolve their id through
    resolve_wid(...): by calling it in their body, or by calling `_per_run()`
    (cassini-2i57.6) when `_per_run()` calls it. `fetch` is intentionally NOT
    checked here since cassini-ngwr (see module docstring) -- it is a literal
    alias of status, not a second FunctionDef with a body of its own; its own
    identity is checked separately, at runtime, in this file."""
    tree = ast.parse(source)
    functions = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
    preamble = functions.get("_per_run")
    preamble_resolves = preamble is not None and _calls(preamble, "resolve_wid")
    names = {"status", "kill", "follow"}
    found = {
        name
        for name in names
        if name in functions
        and (_calls(functions[name], "resolve_wid") or (preamble_resolves and _calls(functions[name], "_per_run")))
    }
    return found == names


class TestTheGuardCatchesTheOriginalBug:
    def test_the_composite_run_cell_shape_is_detected(self) -> None:
        source = """
def rows(runs, *, show_all=False):
    ordered = []
    for key, run in runs.items():
        ordered.append({
            "RUN": f"{run.wid}:{run.run_id[:8]}",
        })
    return ordered
"""
        assert run_cell_names_the_wid(source) is True

    def test_a_bare_run_id_cell_is_caught(self) -> None:
        """The pre-cassini-qf6 shape: run_id only, no wid."""
        source = """
def rows(runs, *, show_all=False):
    ordered = []
    for key, run in runs.items():
        ordered.append({
            "RUN": (run.run_id or "-")[:8],
        })
    return ordered
"""
        assert run_cell_names_the_wid(source) is False

    def test_the_three_directly_checked_commands_resolving_is_detected(self) -> None:
        """fetch is deliberately absent from this snippet -- since
        cassini-ngwr it is a literal alias of status, not a FunctionDef of
        its own, so commands_resolve_wid() no longer looks for one."""
        source = """
def status(id_=None):
    wid = resolve_wid(id_) or worktree_id(root)

def kill(id_=None):
    wid = resolve_wid(id_) or worktree_id(root)

def follow(id_=None):
    wid = resolve_wid(id_) or worktree_id(root)
"""
        assert commands_resolve_wid(source) is True

    def test_the_commands_resolving_through_the_preamble_is_detected(self) -> None:
        source = """
def _per_run(id_):
    wid = resolve_wid(id_) or worktree_id(root)

def status(id_=None):
    run = _per_run(id_)

def kill(id_=None):
    run = _per_run(id_)

def follow(id_=None):
    run = _per_run(id_)
"""
        assert commands_resolve_wid(source) is True

    def test_a_preamble_that_skips_resolve_wid_is_caught(self) -> None:
        source = """
def _per_run(id_):
    wid = id_ or worktree_id(root)

def status(id_=None):
    run = _per_run(id_)

def kill(id_=None):
    run = _per_run(id_)

def follow(id_=None):
    run = _per_run(id_)
"""
        assert commands_resolve_wid(source) is False

    def test_one_command_missing_resolve_wid_is_caught(self) -> None:
        source = """
def status(id_=None):
    wid = resolve_wid(id_) or worktree_id(root)

def kill(id_=None):
    wid = id_ or worktree_id(root)

def follow(id_=None):
    wid = resolve_wid(id_) or worktree_id(root)
"""
        assert commands_resolve_wid(source) is False


def test_run_cell_and_all_four_commands_still_use_the_fix() -> None:
    """The ratchet for cassini-qf6, over the real source."""
    top_source = TOP_PY.read_text()
    main_source = MAIN_PY.read_text()
    assert "def rows(" in top_source, "rows() not found in cassini/top.py -- fix this guard, not the check"
    assert run_cell_names_the_wid(top_source), (
        "top.rows()'s RUN cell no longer names the wid alongside the run_id -- this is the cassini-qf6 "
        "regression: a caller reading only the RUN column can no longer act on what they see"
    )
    assert commands_resolve_wid(main_source), (
        "status()/kill()/follow() no longer all resolve a caller-supplied id through resolve_wid() -- "
        "this is the cassini-qf6 regression: a composite wid:run_id id (from the RUN column) would silently "
        "fail to be found again"
    )


def test_fetch_is_the_same_implementation_as_status() -> None:
    """cassini-ngwr: fetch used to be a byte-identical COPY of status's body
    -- two definitions of "resolve wid, reconcile, report" that could only
    drift apart silently the next time only one of them got fixed. It is now
    a literal alias, so its share of the cassini-qf6 guarantee above comes
    from being status, checked here by identity rather than by re-deriving a
    second AST match for a FunctionDef that no longer exists."""
    from cassini import main

    assert main.fetch is main.status, (
        "cassini fetch is no longer the same object as cassini status -- either restore the alias "
        '(`fetch = app.command("fetch")(status)`), or, if a real second implementation was '
        "reintroduced on purpose, give it back its own entry in commands_resolve_wid()'s direct "
        "AST check above so it stays covered by the cassini-qf6 guarantee"
    )
