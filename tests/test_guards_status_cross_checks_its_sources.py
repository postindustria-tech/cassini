"""STRUCTURAL GUARD for cassini-8h1q's disease: the status path deciding
liveness from one source and reporting it without ever asking the other.

## The disease

`cassini status` and `cassini run`'s in-flight guard read genuinely different
sources about the same worktree:

    cassini status   reconcile(): the run a poll resolved, plus manifest.json at
                     `<root>/<wid>` -- a path scoped to the WORKTREE, holding
                     whatever run finished LAST there
    cassini run      state.is_live(wid, kind=RUN) -- a search over the
                     whole poll, asking about the WHOLE worktree

`reconcile()`'s own liveness line makes the split visible in one expression:

    live = run.is_running if run is not None else state.is_live(wid)

The primary branch asks about ONE run; the fallback asks about the worktree.
Only the second is the question `cassini run` will ask. So a worktree whose
latest-picked run has finished, beside a second run that is genuinely live,
reads "finished" from one command and is refused by the next -- and said so in
complete silence.

## What this guard pins, and what it does not

It pins the WIRING: `reconcile()` calls `_note_source_disagreement()`. The
behavioural proof that the check is correct lives in
tests/test_reconcile_manifest_identity.py::TestTheTwoSourcesOfTruthSayWhenTheyDisagree
(both directions firing, four ordinary states staying silent, and an
unreachable cross-check neither crashing nor claiming agreement).

Those behavioural tests would catch the call being DELETED. What they cannot
catch as reliably is the call being moved inside a branch: they monkeypatch
`state.is_live` and drive a handful of shapes, so a refactor that made the
cross-check conditional on something none of those shapes exercise would leave
them green. This guard asserts the call sits in `reconcile()`'s own body,
unconditionally -- a structural claim a behavioural test cannot make.

It deliberately does NOT try to detect "any future function that reads two
sources and reports one". That pattern is not one-line specifiable (the two
sources have no common shape at the AST level), and a guard whose rule cannot
be written down precisely is one that gets allowlisted into silence.

AST-based rather than regex: this file's own docstring quotes the offending
liveness expression above, and a text scan would grade its own explanation as
an offender. Being shape-based, positive and negative meta-tests suffice --
there is no regex for a would-be-missed variant to slip past.
"""

from __future__ import annotations

import ast
from pathlib import Path

MAIN = Path(__file__).resolve().parent.parent / "cassini" / "main.py"

_STATUS_FN = "reconcile"
_CROSS_CHECK = "_note_source_disagreement"


def _function(tree: ast.AST, name: str) -> ast.FunctionDef | None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def _calls_in_body(fn: ast.AST, name: str) -> list[int]:
    """Line numbers of `name(...)` calls in `fn`'s TOP-LEVEL body only.

    Top-level on purpose: a cross-check nested inside an `if`/`try` is one a
    future branch can skip, which is the regression this guard exists to make
    impossible. `ast.walk` would happily find such a call and report the guard
    satisfied.
    """
    out: list[int] = []
    for stmt in getattr(fn, "body", []):
        for node in ast.walk(stmt) if isinstance(stmt, ast.Expr) else []:
            if isinstance(node, ast.Call):
                func = node.func
                if (isinstance(func, ast.Name) and func.id == name) or (
                    isinstance(func, ast.Attribute) and func.attr == name
                ):
                    out.append(node.lineno)
    return out


def cross_check_lines(source: str, *, fn_name: str = _STATUS_FN, call: str = _CROSS_CHECK) -> list[int]:
    fn = _function(ast.parse(source), fn_name)
    if fn is None:
        return []
    return _calls_in_body(fn, call)


def test_reconcile_cross_checks_its_two_sources():
    lines = cross_check_lines(MAIN.read_text())
    assert lines, (
        f"cassini/main.py's {_STATUS_FN}() does not call {_CROSS_CHECK}() unconditionally in its own "
        f"body -- cassini-8h1q's disease: `cassini status` decides liveness from one source (the run "
        f"a poll resolved, or the worktree-scoped manifest) while `cassini run`'s in-flight guard "
        f"asks a different one, and a disagreement between them is a finding, not something to "
        f"resolve silently in favour of whichever source this code path happened to read."
    )


def test_the_cross_check_function_still_exists():
    """A guard naming a function that has been renamed away is a no-op that
    keeps passing. This is what stops that."""
    assert _function(ast.parse(MAIN.read_text()), _CROSS_CHECK) is not None, (
        f"{_CROSS_CHECK}() is gone from cassini/main.py -- if it was renamed, rename it here too."
    )


class TestTheGuardItselfIsSound:
    """Meta-tests -- positive and negative. AST-based, so there is no regex-slip
    case to pin."""

    def test_positive_a_reconcile_with_no_cross_check_is_caught(self):
        source = """
def reconcile(wid, dest):
    live = run.is_running
    note("state  : running")
"""
        assert cross_check_lines(source) == []

    def test_positive_a_cross_check_hidden_inside_a_branch_is_caught(self):
        """The refactor a behavioural test would not notice: the call is still
        there, but a future branch can skip it."""
        source = """
def reconcile(wid, dest):
    if something:
        _note_source_disagreement(wid, live=live, manifest_=m, this_run_id=rid)
    note("state  : running")
"""
        assert cross_check_lines(source) == []

    def test_positive_a_cross_check_in_a_DIFFERENT_function_is_caught(self):
        source = """
def helper(wid):
    _note_source_disagreement(wid, live=True, manifest_=None, this_run_id=None)

def reconcile(wid, dest):
    note("state  : running")
"""
        assert cross_check_lines(source) == []

    def test_negative_an_unconditional_cross_check_is_not_caught(self):
        source = """
def reconcile(wid, dest):
    live = run.is_running
    _note_source_disagreement(wid, live=live, manifest_=m, this_run_id=rid)
    note("state  : running")
"""
        assert cross_check_lines(source) == [4]

    def test_negative_the_qualified_form_is_not_caught_either(self):
        """A caller reaching it through a module name is still an
        unconditional cross-check."""
        source = """
def reconcile(wid, dest):
    main._note_source_disagreement(wid, live=live, manifest_=m, this_run_id=rid)
"""
        assert cross_check_lines(source) == [3]
