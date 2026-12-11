"""No textual thread worker in the package is started with exclusive=True.

cassini-zih9. `exclusive=True` cancels the workers already running in the
same group. For a thread worker that cancel stops nothing: textual 8.2.8's
Worker.cancel() cancels the asyncio task that awaits loop.run_in_executor(),
and the thread runs on to the end. StatsApp's poll relied on it to keep polls
from overlapping. Instead, every tick cancelled the poll still out, so a poll
slower than the interval never completed for whoever awaited it, and the
cancelled polls kept running and rendering, five at once in one measurement.

The poll now keeps one worker and skips a tick while it is out
(tests/test_stats_app.py::TestAPollSlowerThanTheRefreshIntervalStillLands
proves that through the running app). This file keeps the idiom from coming
back anywhere in the package, in either spelling: `run_worker(...,
thread=True, exclusive=...)` or `@work(thread=True, exclusive=...)`. An
async worker may still be exclusive; cancelling one does stop it.
"""

from __future__ import annotations

import ast

from tests.package_scan import modules, rel


def _is_true(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _is_false(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _starts_a_cancellable_thread_worker(call: ast.Call) -> bool:
    """A `run_worker(...)` call or a `work(...)` decorator call with
    thread=True and an exclusive= that is not literally False (a variable
    may hold True)."""
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
    if name not in ("run_worker", "work"):
        return False
    keywords = {kw.arg: kw.value for kw in call.keywords if kw.arg is not None}
    thread = keywords.get("thread")
    exclusive = keywords.get("exclusive")
    return thread is not None and _is_true(thread) and exclusive is not None and not _is_false(exclusive)


def cancellable_thread_workers(source: str) -> list[int]:
    """Line numbers of every thread worker started with exclusive set."""
    return sorted(
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and _starts_a_cancellable_thread_worker(node)
    )


def test_no_thread_worker_in_the_package_is_exclusive() -> None:
    offenders = {rel(path): lines for path in modules() if (lines := cancellable_thread_workers(path.read_text()))}
    assert offenders == {}, (
        f"thread workers started with exclusive= (file: lines): {offenders}. Cancelling a thread "
        "worker does not stop its thread, so the cancelled work keeps running beside the new one "
        "and whoever awaited it gets WorkerCancelled. Keep one worker and skip while it is still "
        "out, as StatsApp._refresh() does (cassini-zih9)."
    )


class TestTheGuardReadsBothSpellings:
    def test_the_poll_as_it_was_is_caught(self) -> None:
        source = """
class StatsApp(App):
    def _refresh(self):
        return self.run_worker(self._poll_and_render, thread=True, exclusive=True, group="poll")
"""
        assert cancellable_thread_workers(source) == [4]

    def test_keyword_order_and_line_breaks_do_not_hide_it(self) -> None:
        source = """
worker = app.run_worker(
    poll,
    exclusive=True,
    group="poll",
    thread=True,
)
"""
        assert cancellable_thread_workers(source) == [2]

    def test_the_decorator_spelling_is_caught(self) -> None:
        source = """
class StatsApp(App):
    @work(thread=True, exclusive=True)
    def poll(self):
        pass
"""
        assert cancellable_thread_workers(source) == [3]

    def test_an_exclusive_flag_held_in_a_variable_is_caught(self) -> None:
        assert cancellable_thread_workers("app.run_worker(poll, thread=True, exclusive=cancel_older)") == [1]


class TestTheGuardLeavesSafeWorkersAlone:
    def test_a_thread_worker_that_is_not_exclusive_passes(self) -> None:
        source = 'self.run_worker(lambda: self._kill_and_notify(wid, run_id), thread=True, group="kill")'
        assert cancellable_thread_workers(source) == []

    def test_an_explicit_exclusive_false_passes(self) -> None:
        assert cancellable_thread_workers("app.run_worker(poll, thread=True, exclusive=False)") == []

    def test_an_exclusive_async_worker_passes(self) -> None:
        """Cancelling an async worker raises CancelledError at its next
        await, so it does stop."""
        assert cancellable_thread_workers('app.run_worker(fetch(), exclusive=True, group="fetch")') == []
        assert cancellable_thread_workers("@work(exclusive=True)\nasync def fetch(self): pass") == []
