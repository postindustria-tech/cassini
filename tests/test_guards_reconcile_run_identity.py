"""Structural guard from cassini-63e/cassini-h0f: `reconcile()` must keep
comparing the manifest's own `run_id` against the run it is being asked
about before trusting the manifest's data as that run's own -- either via
its own inline comparison, or (cassini-h0f, renamed in cassini-8aob) by
calling remote_manifest_verified()'s own expected_run_id-checking primitive.

## The bug this pins

`reconcile()` (cassini/main.py) read `m` (a manifest.json file, scoped to
the WORKTREE not to any one run) and `run` (a docker-poll-derived RunState,
already fetched by the caller) as two independent facts and combined them
with no check that they named the same run. Whenever they diverged — the
current run's own manifest write hadn't landed yet, or `run.is_running`
read a false negative from a poll that silently dropped the supervisor's
row — `reconcile()` confidently reported a DIFFERENT run's exit code and
per-suite totals as belonging to the run being asked about. Three
consecutive `cassini run --detach` attempts each reported `finished,
exit=0` with a different single suite fresh and the rest STALE, all
pointing at one leftover result directory.

This guard is a SMALL backstop, per cassini-8aob's own direction, not the
primary defense -- the primary defense is that results.attributed_results()
now requires an already-identity-verified Manifest object as an argument,
so there is no remaining code path that can read suite totals without one.
This guard only pins that reconcile() itself keeps ASKING for that proof,
the same shape it had before the rename.

## Why AST rather than a text scan

A plain grep for `run_id` would flag dozens of unrelated display/sort/
label-comparison uses across the codebase (top.py, lifecycle.py) that
have nothing to do with THIS function's specific obligation. The disease
is scoped to one function's own decision: does `reconcile()`'s body
contain EITHER (a) a comparison between an attribute access ending in
`.run_id` on one name and `.run_id` on a DIFFERENT name, combined with
`!=` (or the negated `==`), OR (b, cassini-h0f) a call to
`remote_manifest_verified` with an `expected_run_id` keyword argument --
the primitive's own check, which reconcile() adopted instead of keeping a
hand-rolled comparison? Both are shapes inside one function, not strings
anyone would search for.
"""

from __future__ import annotations

import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _is_run_id_attr(node: ast.expr) -> str | None:
    """The base name, if `node` is `<name>.run_id`; else None."""
    if isinstance(node, ast.Attribute) and node.attr == "run_id" and isinstance(node.value, ast.Name):
        return node.value.id
    return None


def _calls_remote_manifest_verified_with_expected_run_id(node: ast.AST) -> bool:
    """True if `node` is a call to something named `remote_manifest_verified`
    (bare name or an attribute ending in that name) carrying an
    `expected_run_id` keyword argument -- the primitive's own check,
    cassini-h0f's accepted alternative to a hand-rolled inline comparison."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
    if name != "remote_manifest_verified":
        return False
    return any(kw.arg == "expected_run_id" for kw in node.keywords)


def has_cross_run_id_comparison(source: str, *, function_name: str) -> bool:
    """True if `function_name`'s body contains EITHER a `!=`/`==`
    comparison between `X.run_id` and `Y.run_id` for two DIFFERENT names
    X, Y (wherever it sits inside a possibly compound boolean condition),
    OR a call to `remote_manifest_verified(..., expected_run_id=...)` --
    the two accepted shapes of an identity cross-check."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not (isinstance(node, ast.FunctionDef) and node.name == function_name):
            continue
        for sub in ast.walk(node):
            if _calls_remote_manifest_verified_with_expected_run_id(sub):
                return True
            if not isinstance(sub, ast.Compare):
                continue
            if not any(isinstance(op, (ast.Eq, ast.NotEq)) for op in sub.ops):
                continue
            names = [n for n in (_is_run_id_attr(sub.left), *(_is_run_id_attr(c) for c in sub.comparators)) if n]
            if len(set(names)) >= 2:
                return True
        return False  # function found but no such comparison anywhere in it
    return False  # function not found at all -- caller must treat this as failure, not vacuous pass


class TestTheGuardCatchesTheOriginalBug:
    def test_a_function_with_no_run_id_comparison_is_not_flagged_as_having_one(self) -> None:
        source = """
def reconcile(wid, dest, started=None, run=None):
    m = remote_manifest_unchecked(dest)
    if m is None:
        return
    note(f"state: finished, exit={m.exit_code}")
"""
        assert has_cross_run_id_comparison(source, function_name="reconcile") is False

    def test_a_function_with_the_cross_check_is_flagged_as_having_one(self) -> None:
        source = """
def reconcile(wid, dest, started=None, run=None):
    m = remote_manifest_unchecked(dest)
    if m is None:
        return
    if run is not None and run.run_id and m.run_id and m.run_id != run.run_id:
        note("state: UNKNOWN")
        return
    note(f"state: finished, exit={m.exit_code}")
"""
        assert has_cross_run_id_comparison(source, function_name="reconcile") is True

    def test_a_run_id_comparison_against_a_literal_does_not_satisfy_the_check(self) -> None:
        """Comparing `m.run_id == "known-value"` is not an identity
        cross-check between TWO independently-fetched facts -- it is a
        single fact compared to a constant, which proves nothing about
        `run`."""
        source = """
def reconcile(wid, dest, started=None, run=None):
    m = remote_manifest_unchecked(dest)
    if m.run_id == "some-literal":
        return
"""
        assert has_cross_run_id_comparison(source, function_name="reconcile") is False

    def test_a_remote_manifest_verified_call_with_expected_run_id_is_flagged_as_having_one(self) -> None:
        """cassini-h0f: reconcile() adopting the primitive's own check
        (rather than a hand-rolled inline comparison) must still satisfy
        this guard -- the second accepted shape."""
        source = """
def reconcile(wid, dest, started=None, run=None):
    m = remote_manifest_unchecked(dest)
    if m is None:
        return
    if run is not None and run.run_id:
        try:
            remote_manifest_verified(dest, expected_run_id=run.run_id)
        except manifest.ManifestRunMismatch as exc:
            note("state: UNKNOWN")
            return
    note(f"state: finished, exit={m.exit_code}")
"""
        assert has_cross_run_id_comparison(source, function_name="reconcile") is True

    def test_a_remote_manifest_verified_call_with_a_different_keyword_does_not_satisfy_the_check(self) -> None:
        """A call to remote_manifest_verified() with some OTHER keyword (not
        expected_run_id) proves nothing about identity-checking -- must not
        satisfy the guard."""
        source = """
def reconcile(wid, dest, started=None, run=None):
    m = remote_manifest_verified(dest, some_other_kwarg=True)
    if m is None:
        return
"""
        assert has_cross_run_id_comparison(source, function_name="reconcile") is False

    def test_a_run_id_comparison_in_a_DIFFERENT_function_does_not_satisfy_this_one(self) -> None:
        """The guard is scoped to the named function -- a check that lives
        somewhere else (e.g. lifecycle.py's own correct idiom) does not
        prove reconcile() itself still has one."""
        source = """
def some_other_function(parsed, run_id):
    if parsed.run_id == run_id:
        return

def reconcile(wid, dest, started=None, run=None):
    m = remote_manifest_unchecked(dest)
    note(f"state: finished, exit={m.exit_code}")
"""
        assert has_cross_run_id_comparison(source, function_name="reconcile") is False


def test_reconcile_still_cross_checks_manifest_run_id_against_the_runs_own() -> None:
    """The ratchet, over the real source tree. Fails loudly (not vacuously)
    if reconcile() itself goes missing -- a renamed/moved function must not
    silently pass this guard."""
    source = (ROOT / "cassini" / "main.py").read_text()
    assert "def reconcile(" in source, "reconcile() not found in cassini/main.py -- fix this guard, not the check"
    assert has_cross_run_id_comparison(source, function_name="reconcile"), (
        "reconcile() no longer compares the manifest's run_id against the run it is reporting on -- "
        "this is the cassini-63e regression: a manifest belonging to a DIFFERENT run can silently be "
        "reported as this run's own exit code and suite totals"
    )
