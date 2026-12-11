"""Structural guard for cassini-v1l: `RunState.suite` must not be the ONLY
per-suite fact.

## The bug this pins

cassini/model.py's `RunState.suite` answers "which ONE suite is running
right now" by collapsing a merged, chronologically-sorted log into a single
name (or `None`) -- correct for that question, but `tox -p` genuinely runs
several suites concurrently and, before this ticket, there was no field
anywhere that could represent more than one of them at once. That is the
exact disease cassini-286x.3's codebase scan named: "a RunState fact that
answers 'which of several SIMULTANEOUSLY TRUE things' with a single value,
discarding the rest" -- and it is the SAME shape `RunState.supervisor` /
`RunState.supervisors` already solved elsewhere in this class (the plural
exists so the singular cannot silently hide a second instance).

Fixed by adding `RunState.suites` (the plural, set-valued sibling) alongside
the existing `suite` -- so a future refactor cannot silently drop the table
back to a single collapsed name the way `suite` alone did before this
ticket.

## Why AST rather than a text scan

A grep for "suites" would pass on a docstring mention, a local variable, or
an unrelated attribute of some other class. The disease this guards is
specifically "the `RunState` CLASS defines `suite` with no `suites`
property beside it" -- pinning that requires checking the class body for an
actual `@property`-decorated method, not that the string appears somewhere
in the file.
"""

from __future__ import annotations

import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
MODEL_PY = ROOT / "cassini" / "model.py"


def run_state_has_property(source: str, class_name: str, prop_name: str) -> bool:
    """True iff `class_name` defines `prop_name` as an `@property`."""
    tree = ast.parse(source)
    cls = next(
        (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == class_name),
        None,
    )
    if cls is None:
        return False
    for node in cls.body:
        if isinstance(node, ast.FunctionDef) and node.name == prop_name:
            if any(isinstance(d, ast.Name) and d.id == "property" for d in node.decorator_list):
                return True
    return False


class TestTheGuardCatchesTheOriginalBug:
    def test_the_plural_property_is_detected(self) -> None:
        source = """
class RunState:
    @property
    def suite(self):
        return None

    @property
    def suites(self):
        return ()
"""
        assert run_state_has_property(source, "RunState", "suites") is True

    def test_a_missing_plural_is_caught(self) -> None:
        """The pre-cassini-v1l shape: `suite` alone, no `suites` sibling --
        the exact cardinality bug this ticket fixes."""
        source = """
class RunState:
    @property
    def suite(self):
        return None
"""
        assert run_state_has_property(source, "RunState", "suites") is False

    def test_a_plain_method_does_not_satisfy_this_one(self) -> None:
        """A `suites` NAME that is not a `@property` is a different shape --
        every other set-valued `RunState` fact (`supervisors`, `unhealthy`,
        `unhealthy_required`) is a property, never a plain method, and this
        guard is scoped to that convention rather than to the bare name."""
        source = """
class RunState:
    @property
    def suite(self):
        return None

    def suites(self):
        return ()
"""
        assert run_state_has_property(source, "RunState", "suites") is False

    def test_a_different_class_with_the_shape_does_not_satisfy_this_one(self) -> None:
        """Scoped to `RunState` specifically."""
        source = """
class SomeOtherClass:
    @property
    def suite(self):
        return None

    @property
    def suites(self):
        return ()

class RunState:
    @property
    def suite(self):
        return None
"""
        assert run_state_has_property(source, "RunState", "suites") is False


def test_run_state_suites_exists_alongside_suite() -> None:
    """The ratchet for cassini-v1l, over the real source."""
    source = MODEL_PY.read_text()
    assert run_state_has_property(source, "RunState", "suite"), (
        "RunState.suite not found in cassini/model.py -- fix this guard, not the check"
    )
    assert run_state_has_property(source, "RunState", "suites"), (
        "RunState.suites is missing -- this is the cassini-v1l cardinality bug: `suite` answers "
        "'which ONE suite is running' with a single value while `tox -p` genuinely runs several "
        "suites at once, and no plural sibling exists to represent the set (the same defect "
        "`RunState.supervisors` already fixed for `RunState.supervisor`)."
    )
