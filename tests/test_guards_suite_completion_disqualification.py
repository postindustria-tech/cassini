"""Structural guard from cassini-kka: `RunState.suite` must keep
disqualifying a suite whose own tox completion line has already been seen,
rather than reverting to "most recent matching line wins" — the shape that
reports a suite that has already finished as the one still running under
`tox -p`.

## The bug this pins

`RunState.suite` (cassini/model.py) scans a run's combined container output
in reverse and returns the suite named by the first line matching
`_SUITE_RE`. Under `tox -p -o` (live-verified against real tox 4.49.1,
matching this project's own `run_all_tests_host.sh`'s `tox -p -o`
invocation), envs run concurrently and a suite that finishes while another
keeps going leaves its own last line as the most-recent match until the
still-running suite next prints -- so the property confidently named a
suite that had already finished, not merely an imprecise guess.

Fixed by tracking a `done` set of suites whose own completion line
(`_SUITE_DONE_RE`: "<suite>: OK/FAIL/exit", live or the final summary form)
has been seen during the same reverse scan, and only returning an activity
match for a suite NOT already in that set.

## Why AST rather than a text scan

A grep for `_SUITE_DONE_RE` would only prove the pattern exists somewhere in
the module, not that `RunState.suite` itself actually consults it before
returning -- the disease is a specific control-flow shape (a membership
check gating the return), not a name appearing in the file.
"""

from __future__ import annotations

import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
MODEL_PY = ROOT / "cassini" / "model.py"


def suite_property_disqualifies_completed_suites(source: str) -> bool:
    """True iff the `suite` function's body BOTH references `_SUITE_DONE_RE`
    AND contains a `<name> not in <collection>` comparison -- the shape of
    "only return an activity match if that suite hasn't already finished".
    False if either half is missing (the completion regex was removed, or
    referenced but never actually gates the return)."""
    tree = ast.parse(source)
    func = next(
        (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "suite"),
        None,
    )
    if func is None:
        return False
    references_done_re = any(isinstance(n, ast.Name) and n.id == "_SUITE_DONE_RE" for n in ast.walk(func))
    if not references_done_re:
        return False
    has_not_in_check = any(
        isinstance(n, ast.Compare) and any(isinstance(op, ast.NotIn) for op in n.ops) for n in ast.walk(func)
    )
    return has_not_in_check


class TestTheGuardCatchesTheOriginalBug:
    def test_the_disqualifying_shape_is_detected(self) -> None:
        source = """
def suite(self):
    done = set()
    for line in reversed(lines):
        done_m = _SUITE_DONE_RE.search(line)
        if done_m:
            done.add(done_m.group("suite"))
            continue
        m = _SUITE_RE.search(line)
        if m:
            name = m.group("suite")
            if name not in done:
                return name
    return None
"""
        assert suite_property_disqualifies_completed_suites(source) is True

    def test_a_missing_done_re_reference_is_caught(self) -> None:
        """The pre-cassini-kka shape: no completion-line detection at all."""
        source = """
def suite(self):
    for line in reversed(lines):
        m = _SUITE_RE.search(line)
        if m:
            return m.group("suite")
    return None
"""
        assert suite_property_disqualifies_completed_suites(source) is False

    def test_a_referenced_but_unused_done_re_is_caught(self) -> None:
        """The regex is imported/mentioned but never actually gates the
        return -- dead code that LOOKS like the guard but does nothing."""
        source = """
def suite(self):
    _ = _SUITE_DONE_RE
    for line in reversed(lines):
        m = _SUITE_RE.search(line)
        if m:
            return m.group("suite")
    return None
"""
        assert suite_property_disqualifies_completed_suites(source) is False

    def test_a_different_function_with_the_shape_does_not_satisfy_this_one(self) -> None:
        """Scoped to the `suite` function specifically."""
        source = """
def some_other_function(lines):
    done = set()
    if "x" not in done:
        return "x"

def suite(self):
    for line in reversed(lines):
        m = _SUITE_RE.search(line)
        if m:
            return m.group("suite")
    return None
"""
        assert suite_property_disqualifies_completed_suites(source) is False


def test_run_state_suite_still_disqualifies_a_completed_suite() -> None:
    """The ratchet for cassini-kka, over the real source."""
    source = MODEL_PY.read_text()
    assert "def suite(" in source, "RunState.suite not found in cassini/model.py -- fix this guard, not the check"
    assert suite_property_disqualifies_completed_suites(source), (
        "RunState.suite no longer disqualifies a suite whose own completion line has been seen -- this is "
        "the cassini-kka regression: under `tox -p`, a suite that already finished can silently be reported "
        "as the one still running, since it was the most recent match before the still-running suite's next line"
    )
