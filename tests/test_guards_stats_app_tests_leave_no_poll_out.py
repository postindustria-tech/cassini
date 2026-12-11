"""STRUCTURAL GUARD for cassini-2i57.42: a StatsApp test settles its polls.

StatsApp polls on threads. A test that enters `app.run_test()` directly can
render its own snapshot before on_mount's poll has landed, and the poll then
replaces it. It can also leave the app with a poll out, and a poll that lands
while run_test() tears the screen down fails on a widget that is already gone
(NoMatches '#host'), because run_test() removes the widgets before it cancels
the workers. Both pass on a quiet machine. The second failed the pre-commit
gate at a load average of 110-147.

tests/test_stats_app.py's `run_settled()` starts the body with no worker out
and tears the app down with none out. This guard holds every `.run_test(`
call under tests/ to that one helper, except in the tests named in
`_OWN_THEIR_POLLS`, which wait for their own polls, and in `_DEFERRED`, the
capture-marked ones not moved yet.

AST, not text: docstrings here and in tests/test_stats_app.py name run_test()
in prose, and only a call counts. The call is matched by its attribute name
whatever the receiver is, so `app.run_test()` and `StatsApp(...).run_test()`
are both found.
"""

from __future__ import annotations

import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parent

_THIS_FILE = Path(__file__).name

# The one function that calls run_test() on behalf of the tests that do not
# own their polls.
_HELPER = ("test_stats_app.py", "run_settled")

# Tests whose point is a poll still out, or that hold one on purpose. Each
# waits for its own poll before it leaves; run_settled() would wait forever
# on the held ones.
_OWN_THEIR_POLLS = frozenset(
    {
        ("test_stats_app.py", "test_a_contended_clock_would_have_failed_the_old_style_assertion"),
        ("test_stats_app.py", "test_a_trivial_ui_action_stays_fast_while_a_slow_poll_runs"),
        ("test_stats_app.py", "test_the_slow_polls_own_result_still_reaches_the_screen"),
        ("test_stats_app.py", "test_ticks_during_a_slow_poll_neither_cancel_it_nor_start_another"),
        ("test_stats_app.py", "test_a_kill_during_a_poll_is_followed_by_a_poll_that_starts_after_it"),
        ("test_fleet_dashboard.py", "test_refreshes_do_not_overlap_or_cancel_a_slow_read"),
    }
)

# Capture-marked, so outside the fast gate, and their polls are real
# box_stats() round trips. Same disease, not moved yet: cassini-2i57.42's
# disease scan lists both as DEFER.
_DEFERRED = frozenset(
    {
        ("test_scenario_stats_app.py", "test_pressing_k_kills_only_the_selected_runs_run_id"),
        ("test_stats_live.py", "test_the_running_app_refreshes_from_the_real_daemon"),
    }
)

_ALLOWED = frozenset({_HELPER, *_OWN_THEIR_POLLS, *_DEFERRED})


def run_test_calls(source: str) -> list[tuple[str, int]]:
    """(innermost enclosing function, line) of every `<anything>.run_test(...)`
    call in `source`; `<module>` for a call outside any function."""
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, enclosing: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                visit(child, child.name)
                continue
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr == "run_test":
                found.append((enclosing, child.lineno))
            visit(child, enclosing)

    visit(ast.parse(source), "<module>")
    return found


def _scan(root: Path) -> dict[tuple[str, str], list[int]]:
    """Every run_test() call under `root`, keyed by (file, enclosing function)."""
    calls: dict[tuple[str, str], list[int]] = {}
    for path in sorted(root.rglob("*.py")):
        name = path.relative_to(root).as_posix()
        if name == _THIS_FILE:
            continue
        for function, line in run_test_calls(path.read_text()):
            calls.setdefault((name, function), []).append(line)
    return calls


def offenders(root: Path = TESTS) -> list[str]:
    return [
        f"{name}:{line} in {function}()"
        for (name, function), lines in _scan(root).items()
        if (name, function) not in _ALLOWED
        for line in lines
    ]


def test_every_statsapp_test_enters_through_run_settled():
    found = offenders()
    assert not found, (
        f"{found} call run_test() directly. Use run_settled(app) from tests/test_stats_app.py, so the "
        "body starts after on_mount's poll has landed and the app is torn down with no poll out. A test "
        "whose point is a poll still out waits for that poll itself and is listed in _OWN_THEIR_POLLS."
    )


def test_every_exemption_still_calls_run_test():
    """An exemption whose test was renamed or moved would go on exempting a
    name nothing uses, and the helper itself must be found, or this scan
    reads nothing and the guard above passes on zero calls."""
    calls = _scan(TESTS)
    stale = sorted(entry for entry in _ALLOWED if entry not in calls)
    assert not stale, f"exempted, but no run_test() call is found there: {stale}"


class TestTheGuardWouldCatchARawRunTest:
    """Meta-tests, positive and negative, over planted files."""

    def test_positive_a_test_entering_run_test_directly_is_caught(self, tmp_path):
        (tmp_path / "test_x.py").write_text(
            "async def test_x():\n    app = StatsApp()\n    async with app.run_test():\n        pass\n"
        )
        assert offenders(tmp_path) == ["test_x.py:3 in test_x()"]

    def test_positive_a_chained_call_on_a_fresh_app_is_caught(self, tmp_path):
        """Would-be-missed: the receiver is a call, not a name, as in the
        kill-verdict tests that used to build the app inline."""
        (tmp_path / "test_x.py").write_text(
            "async def test_x():\n    async with StatsApp(observer=o).run_test(size=(80, 24)) as pilot:\n        pass\n"
        )
        assert offenders(tmp_path) == ["test_x.py:2 in test_x()"]

    def test_positive_an_exempt_name_in_another_file_is_still_caught(self, tmp_path):
        """An exemption is a (file, function) pair, not a bare name."""
        (tmp_path / "test_other.py").write_text(
            "async def run_settled(app):\n    async with app.run_test():\n        pass\n"
        )
        assert offenders(tmp_path) == ["test_other.py:2 in run_settled()"]

    def test_negative_a_test_entering_through_run_settled_is_clean(self, tmp_path):
        (tmp_path / "test_x.py").write_text(
            "async def test_x():\n    async with run_settled(StatsApp()) as pilot:\n        pass\n"
        )
        assert offenders(tmp_path) == []

    def test_negative_the_helper_itself_is_clean(self, tmp_path):
        (tmp_path / "test_stats_app.py").write_text(
            "async def run_settled(app, **kw):\n    async with app.run_test(**kw) as pilot:\n        yield pilot\n"
        )
        assert offenders(tmp_path) == []

    def test_negative_run_test_named_in_a_docstring_is_clean(self, tmp_path):
        (tmp_path / "test_x.py").write_text('"""Drives the app through App.run_test()."""\n')
        assert offenders(tmp_path) == []
