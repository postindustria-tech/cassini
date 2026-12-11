"""Structural guard from cassini-g98: a test must not decide pass/fail by
reading a wall clock (`time.monotonic()`/`time.perf_counter()`/`time.time()`)
before/after an action and asserting the delta is under a fixed budget.

## The bug this pins

tests/test_stats_app.py:189 and :390 each computed
`elapsed = time.monotonic() - t0` across an `await pilot.pause()` and
asserted `elapsed < 0.5` as proof the asyncio event loop was not blocked by
a slow poll/kill. The claim (the loop is not blocked) is real; the proof was
a stopwatch. 0.5s is a guess about how fast this machine is -- a genuinely
non-blocking loop can still take longer than that under contention, so the
assertion could go red while the property it claims to prove still held.

Fixed by asserting ORDER instead: right after the awaited action, the slow
background worker has not finished yet (`not worker.is_finished`). That is
true on any machine at any load, and strictly stronger than "under 0.5s" --
a blocked loop cannot satisfy it either, since the awaited action itself
would never have returned. This guard ratchets that no test function in
tests/test_stats_app.py reintroduces the wall-clock form.

## Why AST rather than a text scan

A literal grep for `elapsed <` or `assert elapsed` is exactly the kind of
"regex-able form" a renamed variable slips past -- `dt = time.monotonic() -
t0; assert dt < 0.5` is the same disease under a different name. The guard
below matches the SHAPE (a name assigned from a subtraction where either
operand is a `.monotonic()`/`.perf_counter()`/`.time()` call, later compared
with `<`/`<=` against a numeric constant), not the literal text "elapsed".

It also has to NOT flag this bug's own regression test
(TestG98TheWallClockProofCanGoRedWithoutABlockedLoop), which deliberately
reconstructs the OLD wall-clock assertion inside a `with pytest.raises(...)`
block to prove the fix was for a real defect -- that is documentation of the
disease, not a live instance of it, so asserts nested inside a
`pytest.raises` context are excluded.
"""

from __future__ import annotations

import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATS_APP_TESTS = ROOT / "tests" / "test_stats_app.py"

_CLOCK_ATTRS = {"monotonic", "perf_counter", "time"}


def _is_clock_call(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and (
        (isinstance(node.func, ast.Attribute) and node.func.attr in _CLOCK_ATTRS)
        or (isinstance(node.func, ast.Name) and node.func.id in _CLOCK_ATTRS)
    )


def _is_pytest_raises_with(node: ast.With) -> bool:
    for item in node.items:
        expr = item.context_expr
        call = expr.func if isinstance(expr, ast.Call) else None
        if isinstance(call, ast.Attribute) and call.attr == "raises":
            return True
        if isinstance(call, ast.Name) and call.id == "raises":
            return True
    return False


class _WallClockBudgetFinder(ast.NodeVisitor):
    """Walks one test_* function's body. Collects names assigned from a
    clock-delta subtraction, then flags any assert (outside a
    `pytest.raises` block) comparing such a name with `<`/`<=` against a
    numeric constant."""

    def __init__(self) -> None:
        self.elapsed_names: set[str] = set()
        self.hit = False
        self._raises_depth = 0

    def visit_Assign(self, node: ast.Assign) -> None:
        value = node.value
        # elapsed = clock() - t0   OR   elapsed = (clock() - t0) + slop
        candidates = [value]
        if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
            candidates = [value.left, value.right]
        for candidate in candidates:
            if isinstance(candidate, ast.BinOp) and isinstance(candidate.op, ast.Sub):
                if _is_clock_call(candidate.left) or _is_clock_call(candidate.right):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            self.elapsed_names.add(target.id)
        self.generic_visit(node)

    def visit_With(self, node: ast.With) -> None:
        is_raises = _is_pytest_raises_with(node)
        if is_raises:
            self._raises_depth += 1
        self.generic_visit(node)
        if is_raises:
            self._raises_depth -= 1

    def visit_Assert(self, node: ast.Assert) -> None:
        if self._raises_depth == 0 and isinstance(node.test, ast.Compare):
            cmp = node.test
            if len(cmp.ops) == 1 and isinstance(cmp.ops[0], (ast.Lt, ast.LtE)):
                left = cmp.left
                right = cmp.comparators[0]
                if (
                    isinstance(left, ast.Name)
                    and left.id in self.elapsed_names
                    and isinstance(right, ast.Constant)
                    and isinstance(right.value, (int, float))
                ):
                    self.hit = True
        self.generic_visit(node)


def wall_clock_budget_assertions(source: str) -> list[str]:
    """Every test_* function that computes a clock-delta ("elapsed") value
    and later asserts (outside a `pytest.raises` block) that it is under a
    fixed numeric budget. Returns function names. An empty result means no
    test in the source decides pass/fail from a wall clock."""
    tree = ast.parse(source)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not node.name.startswith("test_"):
            continue
        finder = _WallClockBudgetFinder()
        for stmt in node.body:
            finder.visit(stmt)
        if finder.hit:
            offenders.append(node.name)
    return offenders


class TestTheGuardCatchesTheOriginalBug:
    def test_the_original_elapsed_under_budget_form_is_caught(self) -> None:
        source = """
async def test_a_trivial_ui_action_stays_fast_while_a_slow_poll_runs():
    t0 = time.monotonic()
    await pilot.pause()
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5
"""
        assert wall_clock_budget_assertions(source) == ["test_a_trivial_ui_action_stays_fast_while_a_slow_poll_runs"]

    def test_a_renamed_variable_is_still_caught(self) -> None:
        """The disease is a SHAPE, not the literal name 'elapsed' -- a
        naive `grep 'assert elapsed'` would miss this; the AST match does
        not, because it tracks the clock-delta assignment by its RHS shape
        and follows whatever name it was bound to."""
        source = """
async def test_a_trivial_ui_action_stays_fast_while_a_slow_kill_runs():
    t0 = time.monotonic()
    await pilot.pause()
    dt = time.monotonic() - t0
    assert dt < 0.5
"""
        assert wall_clock_budget_assertions(source) == ["test_a_trivial_ui_action_stays_fast_while_a_slow_kill_runs"]

    def test_the_ordering_style_replacement_is_not_flagged(self) -> None:
        source = """
async def test_a_trivial_ui_action_stays_fast_while_a_slow_poll_runs():
    worker = app._refresh()
    await pilot.pause()
    assert not worker.is_finished
"""
        assert wall_clock_budget_assertions(source) == []

    def test_a_deadline_poll_loop_is_not_flagged(self) -> None:
        """A retry-until-timeout loop (`while time.monotonic() < deadline`)
        tolerates a slow machine by iterating longer -- it never fails
        outright, so it is not the same disease and must not be flagged."""
        source = """
def test_something_eventually_happens():
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if condition():
            break
"""
        assert wall_clock_budget_assertions(source) == []

    def test_an_assertion_documenting_the_old_style_inside_pytest_raises_is_not_flagged(self) -> None:
        """cassini-g98's own regression test reconstructs the OLD assertion
        on purpose, inside `with pytest.raises(AssertionError):`, to prove
        the fix removed a real defect -- that is documentation, not a live
        instance of the disease, and must not be flagged."""
        source = """
async def test_a_contended_clock_would_have_failed_the_old_style_assertion():
    t0 = time.monotonic()
    await pilot.pause()
    elapsed = (time.monotonic() - t0) + 0.6
    assert not worker.is_finished
    with pytest.raises(AssertionError):
        assert elapsed < 0.5
"""
        assert wall_clock_budget_assertions(source) == []


def test_no_wall_clock_budget_assertion_in_test_stats_app() -> None:
    """The ratchet for cassini-g98, over the real source."""
    offenders = wall_clock_budget_assertions(STATS_APP_TESTS.read_text())
    assert not offenders, (
        "these test functions in tests/test_stats_app.py decide pass/fail from a wall-clock read against a "
        "fixed budget instead of an observable ordering property -- a genuinely non-blocking event loop can "
        "still take longer than the budget under machine contention, so the assertion can go red while the "
        "property it claims to prove still holds (cassini-g98):\n  " + "\n  ".join(offenders)
    )
