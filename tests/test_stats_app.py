"""StatsApp's rendering, driven headless via textual's own test harness
(App.run_test()) — no real terminal, no daemon. `_render()` is what these
tests drive: the pure half that takes an already-fetched BoxStats and
paints widgets, split from `_refresh()` (the only part that touches the
box) specifically so this is possible.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import threading
import time
from collections.abc import AsyncIterator

import pytest
from textual.pilot import Pilot
from textual.widgets import DataTable, Static

from cassini import kill, labels, model, stats_app, top
from cassini.model import DaemonTime, Observation, RunState
from cassini.stats import BoxStats, CacheRow, DiskStats, parse_disk
from cassini.stats_app import StatsApp, _disk_line, _host_line
from cassini.top import HostStats
from tests import capabilities


def _stats(
    *,
    disk: DiskStats | None = ...,
    cache: tuple[CacheRow, ...] = (),
    runs: dict[str, RunState] | None = None,
    error: str | None = None,
) -> BoxStats:
    if disk is ...:
        disk = DiskStats(avail="18G", use_percent="63%")
    return BoxStats(
        host=HostStats(cores=8, load1=1.50, load5=1.20, mem_total_gb=32.0, mem_used_gb=10.0, psi_cpu=2.3),
        disk=disk,
        cache=cache,
        runs=runs or {},
        error=error,
    )


def _run_state(wid: str, worktree: str, branch: str, *, running: bool, run_id: str | None = None) -> RunState:
    """A one-container run — a supervisor, running or already exited —
    shaped like tests/test_model.py's own fixtures build them, so this
    exercises the exact same label reading top.rows() relies on rather
    than a shape invented for this file alone.

    run_id defaults to None (the bare-wid, run-id-less shape most existing
    fixtures here want); pass it explicitly for the per-row-kill tests,
    which need RunState.run_id to answer with a real value — the same
    "cassini.run-id" label lifecycle.start_run stamps on a real supervisor.
    """
    labels = {
        "cassini.owner": "cassini",
        "cassini.wid": wid,
        "cassini.worktree": worktree,
        "cassini.branch": branch,
        "cassini.role": "supervisor",
    }
    if run_id is not None:
        labels["cassini.run-id"] = run_id
    return RunState(
        observed_at=DaemonTime(info={"SystemTime": "2026-08-13T12:05:00.000000000Z"}),
        containers=(
            Observation(
                {
                    "State": {
                        "Running": running,
                        "StartedAt": "2026-08-13T12:00:00.000000000Z",
                        "ExitCode": 0 if not running else None,
                    },
                    "Config": {"Labels": labels},
                }
            ),
        ),
    )


@pytest.fixture(autouse=True)
def _default_box_stats(monkeypatch):
    """`on_mount` calls `self._refresh()` immediately (stats_app.py:128),
    which spawns a worker that calls the real, network-touching `box_stats()`
    the instant any test mounts a `StatsApp(...)` -- whether or not that test's
    own point is `_render()`'s behavior on a hand-built snapshot. Give every
    test a safe, error-free default so it isn't racing a real SSH round trip
    in the background; a test that needs a specific `box_stats()` behavior
    still monkeypatches it itself, inside the test body, which overrides this
    default (cassini-ufr)."""
    monkeypatch.setattr(stats_app, "box_stats", lambda observer: _stats())


@pytest.fixture(autouse=True)
def _quiet_worktree(monkeypatch):
    """cassini-5kxe gave `_kill_and_notify` a real liveness re-poll, and
    `state.run_work_still_live()` shells out to the daemon. Every test here
    that drives `action_kill_run()` would otherwise make a real `docker ps`
    during `make test-fast` -- the batch whose whole contract (Makefile,
    test-fast) is that it reaches no shared resource and is safe from ANY
    worktree.

    Exactly `_default_box_stats`'s reasoning one function up, for the other
    daemon-touching call this module now makes: default it to the safe,
    error-free answer; a test that needs a specific one patches it in its own
    body, which overrides this.

    Patched at `is_live`, the lowest daemon-touching call, rather than at
    `run_work_still_live` itself: that leaves the real predicate -- its
    kind=RUN scope and its swallow-on-unreachable -- running for real in every
    test here, so what these exercise is the shipped rule with only the
    round trip stubbed out."""
    monkeypatch.setattr("cassini.state.is_live", lambda observer, wid, *, kind=None: False)


@contextlib.asynccontextmanager
async def run_settled(app: StatsApp, **run_test_kwargs) -> AsyncIterator[Pilot]:
    """`app.run_test()`, with no worker out when the test body starts and
    none out when the app is torn down (cassini-2i57.42).

    The app polls on threads, so only waiting for a poll says when it has
    landed, and a loaded machine can hold one back as long as it likes.
    on_mount starts a poll before the body runs, and 'k' starts one after
    each kill. A poll that lands after the body rendered its own snapshot
    replaces that snapshot. One that lands while run_test() tears the screen
    down fails on a widget that is already gone (NoMatches '#host'):
    run_test() removes the widgets before it cancels the workers, the reverse
    of App.run().

    A test whose point is a poll still out, or that holds one, cannot use
    this, because the wait at the end would not return until that poll did.
    TestG98TheWallClockProofCanGoRedWithoutABlockedLoop,
    TestThePollDoesNotFreezeTheEventLoop and
    TestAPollSlowerThanTheRefreshIntervalStillLands call run_test() and wait
    for their own polls."""
    async with app.run_test(**run_test_kwargs) as pilot:
        await _no_worker_out(app)
        yield pilot
        await _no_worker_out(app)


async def _no_worker_out(app: StatsApp) -> None:
    """Wait until the app has no worker out. A kill's last step starts the
    poll after it, so a worker that finishes can leave another one out: wait
    again until none is."""
    while out := [worker for worker in app.workers if not worker.is_finished]:
        await app.workers.wait_for_complete(out)


class TestTheHostAndDiskLines:
    def test_the_host_line_names_every_figure(self):
        line = _host_line(_stats())
        assert "8" in line  # cores
        assert "1.50" in line and "1.20" in line  # load1/load5
        assert "10.0" in line and "32.0" in line  # mem used/total
        assert "2.3%" in line  # psi

    def test_a_run_with_no_psi_reading_says_so_not_zero(self):
        stats = _stats()
        no_psi = BoxStats(
            host=HostStats(
                cores=stats.host.cores,
                load1=stats.host.load1,
                load5=stats.host.load5,
                mem_total_gb=stats.host.mem_total_gb,
                mem_used_gb=stats.host.mem_used_gb,
                psi_cpu=None,
            ),
            disk=stats.disk,
            cache=stats.cache,
        )
        line = _host_line(no_psi)
        assert "psi(cpu) -" in line, f"a missing PSI reading was rendered as a number: {line!r}"

    def test_disk_headroom_is_named(self):
        assert "18G" in _disk_line(_stats())
        assert "63%" in _disk_line(_stats())

    def test_a_box_with_no_srv_filesystem_says_so_not_a_blank(self):
        line = _disk_line(_stats(disk=None))
        assert "not available" in line


class TestTheHostLineNamesTheBoxItIsDescribing:
    """cassini-ns3d: `_host_line()` printed cores, load, memory and PSI for an
    unnamed machine.

    That is cassini-dche's false-evidence shape, and the surface dche's own
    structural guard explicitly could not reach -- see
    tests/test_guards_host_named_in_prose_carries_provenance.py's docstring:
    "An output surface that names NO host at all (cassini stats/top, which
    still print the box's cores, load and disk without ever saying which box).
    An absent line has no AST node." So this is pinned behaviourally, which is
    the only way it can be.

    The requirement is not "a host appears somewhere". It is that this line
    says the SAME thing about which box, and who chose it, that every other
    cassini surface already says -- so the tests below assert agreement with
    main.host_phrase() rather than a wording invented here.
    """

    def test_the_line_says_which_box_the_figures_are_from(self, monkeypatch):
        monkeypatch.setenv("REMOTE_TEST_HOST", "worker-a-vm")
        line = _host_line(_stats())
        assert "worker-a-vm" in line, (
            f"the host line reports cores/load/mem for an unnamed machine: {line!r}. An agent "
            "reading it cannot tell which box produced these figures."
        )
        assert "REMOTE_TEST_HOST" in line, (
            f"the box is named but not where that name came from: {line!r}. A requested host and "
            "a defaulted one that happen to resolve alike are the case cassini-dche is about."
        )

    def test_an_unset_override_is_named_as_a_default_not_silently_resolved(self, monkeypatch):
        monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)
        line = _host_line(_stats())
        assert "default" in line, f"a defaulted host read as a chosen one: {line!r}"
        assert "REMOTE_TEST_HOST" in line, f"name the var that was NOT set -- that is the actionable half: {line!r}"

    def test_the_phrase_matches_what_every_other_cassini_surface_reports(self, monkeypatch):
        """The whole point of reusing host_phrase() rather than re-wording it:
        `cassini stats` and `cassini status` must not describe the same box in
        two different vocabularies."""
        from cassini import main as main_module

        for value in ("worker-a-vm", None):
            if value is None:
                monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)
            else:
                monkeypatch.setenv("REMOTE_TEST_HOST", value)
            assert main_module.host_phrase() in _host_line(_stats()), (
                f"the stats host line does not carry the same provenance phrase "
                f"{main_module.host_phrase()!r} that cassini status/run/logs already print"
            )

    def test_the_figures_are_still_all_there(self, monkeypatch):
        """Naming the box is additive -- it must not cost a reading."""
        monkeypatch.setenv("REMOTE_TEST_HOST", "worker-a-vm")
        line = _host_line(_stats())
        assert "cores 8" in line
        assert "1.50" in line and "1.20" in line
        assert "10.0" in line and "32.0" in line
        assert "2.3%" in line


class TestTheAppRendersASnapshotItWasHanded:
    """run_test() drives the app headless — no terminal, no set_interval
    tick required, since _render() is called directly rather than through
    _refresh()'s box_stats() call."""

    @pytest.mark.asyncio
    async def test_the_cache_table_gets_one_row_per_kind(self):
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            app._render(_stats(cache=(CacheRow("Build Cache", "50", "0", "5.5GB", "5.5GB (100%)"),)))
            table = app.query_one("#cache", DataTable)
            assert table.row_count == 1
            row = list(table.get_row_at(0))
            assert row == ["Build Cache", "50", "0", "5.5GB", "5.5GB (100%)"]

    @pytest.mark.asyncio
    async def test_a_second_render_replaces_the_table_not_appends_to_it(self):
        """set_interval calls _refresh() -> _render() repeatedly — a table
        that only ever grows would misreport every reclaim as a new row
        arriving beside the old one instead of Docker's own count moving."""
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            app._render(_stats(cache=(CacheRow("Images", "10", "2", "3.2GB", "1.1GB (34%)"),)))
            app._render(_stats(cache=(CacheRow("Images", "12", "3", "4.0GB", "2.0GB (50%)"),)))
            table = app.query_one("#cache", DataTable)
            assert table.row_count == 1, f"the cache table grew instead of refreshing: {table.row_count} rows"
            assert list(table.get_row_at(0))[1] == "12"

    @pytest.mark.asyncio
    async def test_the_host_and_disk_widgets_update_on_render(self):
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            app._render(_stats())
            host_text = app.query_one("#host", Static).content
            disk_text = app.query_one("#disk", Static).content
            assert "63%" in str(disk_text)
            assert "8" in str(host_text)

    @pytest.mark.asyncio
    async def test_the_default_interval_reaches_set_interval(self):
        """A construction-only test would not catch a swapped/dropped
        argument; assert the value the app was given is the value it holds."""
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator(), interval=1.5)
        assert app._interval == 1.5


class TestG98TheWallClockProofCanGoRedWithoutABlockedLoop:
    """cassini-g98: the two sites below (TestThePollDoesNotFreezeTheEventLoop
    and TestTheKillDoesNotFreezeTheEventLoop) used to decide pass/fail from
    `time.monotonic()` elapsed < 0.5s, not from whether the loop was
    actually blocked -- fixed to assert ORDER instead (not worker.is_finished).
    This guards against the wall-clock style coming back: with a
    monkeypatched clock standing in for a loaded machine (deterministic,
    not dependent on actually loading this box, since a real load spike is
    exactly the failure mode this bug describes and isn't reproducible on
    demand), the OLD proof would have gone red even though the property it
    claims to prove genuinely held -- while the ordering proof, unaffected
    by the clock, correctly does not."""

    @pytest.mark.asyncio
    async def test_a_contended_clock_would_have_failed_the_old_style_assertion(self, monkeypatch):
        import time

        def slow_box_stats(observer):
            time.sleep(1.5)
            return _stats()

        monkeypatch.setattr("cassini.stats_app.box_stats", slow_box_stats)

        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with app.run_test() as pilot:
            worker = app._refresh()  # kicks off the 1.5s "poll" in the background
            t0 = time.monotonic()
            await pilot.pause()
            # Stand-in for a loaded box: 0.6s of scheduling overhead added
            # to whatever pilot.pause() genuinely took, though the event
            # loop was never touched by slow_box_stats -- nothing about
            # cassini caused this delay. A real load spike is exactly this
            # failure mode and isn't reproducible on demand, so it's
            # injected directly rather than by patching the global clock
            # (which textual/asyncio/pytest-asyncio also read, and would
            # corrupt in ways unrelated to this test).
            elapsed = (time.monotonic() - t0) + 0.6

            # The property that matters -- the loop was not blocked -- is
            # provable by ORDER regardless of the contended clock, and
            # today's fixed sites use exactly this form:
            assert not worker.is_finished, (
                "the slow poll already finished before a trivial UI action landed — "
                "the event loop is blocked on box_stats() again"
            )

            # ...whereas the OLD wall-clock style this bug removed would
            # have failed here, despite the property above genuinely
            # holding -- proof that removing the clock fixed a real defect,
            # not a style preference.
            with pytest.raises(AssertionError):
                assert elapsed < 0.5, (
                    f"a trivial UI action took {elapsed:.2f}s while a 1.5s poll was in flight — "
                    "the event loop is blocked on box_stats() again"
                )
            await worker.wait()


class TestThePollDoesNotFreezeTheEventLoop:
    """cassini-qay.34: box_stats() is ~2s of blocking subprocess I/O
    (three sequential SSH-touching calls, measured live), and it used to
    run DIRECTLY on the asyncio loop set_interval schedules against — the
    same loop textual uses for input handling and rendering. A keypress
    landing mid-poll was not merely slow to redraw; it was not even READ
    until the blocking call returned, for however long that poll took.
    Reported live: "the delay between hitting a key and seeing the result
    is ~1-2s, not instant."

    Proven here with a fabricated slow box_stats() (deterministic, not
    dependent on real network timing) rather than the real ~2s figure:
    a trivial async action (Pilot.pause) must complete quickly WHILE a
    slow poll is in flight in the background, which is only possible if
    the poll is not running on the same loop that action needs.
    """

    @pytest.mark.asyncio
    async def test_a_trivial_ui_action_stays_fast_while_a_slow_poll_runs(self, monkeypatch):
        import time

        def slow_box_stats(observer):
            time.sleep(1.5)
            return _stats()

        monkeypatch.setattr("cassini.stats_app.box_stats", slow_box_stats)
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with app.run_test() as pilot:
            worker = app._refresh()  # kicks off the 1.5s "poll" in the background
            await pilot.pause()
            # cassini-g98: prove the loop was not blocked by ORDER, not by
            # a stopwatch. A trivial UI action (Pilot.pause) completing
            # while the slow poll is demonstrably still in flight is true
            # on any machine at any load; a blocked loop could not satisfy
            # it either, since pilot.pause() itself would never return.
            assert not worker.is_finished, (
                "the slow poll already finished before a trivial UI action landed — "
                "the event loop is blocked on box_stats() again"
            )
            await worker.wait()  # let the slow poll finish before the test tears the app down

    @pytest.mark.asyncio
    async def test_the_slow_polls_own_result_still_reaches_the_screen(self, monkeypatch):
        """The fix must not turn the poll into fire-and-forget — the
        result of the SLOW call still has to land on the widgets once it
        finishes, just not block anything while it is in flight."""
        import time

        def slow_box_stats(observer):
            time.sleep(1.0)
            return _stats(cache=(CacheRow("Build Cache", "50", "0", "5.5GB", "5.5GB (100%)"),))

        monkeypatch.setattr("cassini.stats_app.box_stats", slow_box_stats)
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with app.run_test():
            await app._refresh().wait()
            table = app.query_one("#cache", DataTable)
            assert table.row_count == 1
            assert list(table.get_row_at(0))[0] == "Build Cache"


class _HeldPolls:
    """A `box_stats()` stand-in whose calls block until a test lets them return.

    `release(through=n)` lets the first n calls return; `close()` lets every
    call return. It counts how many calls run at once, so a test can tell one
    poll in flight from several, and it puts each call's sequence number in
    its cache row, so a test can tell which poll's result is on screen.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._released = 0
        self._closed = False
        self.started = 0
        self.running = 0
        self.peak = 0

    def release(self, *, through: int) -> None:
        with self._cond:
            self._released = through
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def __call__(self, observer) -> BoxStats:
        with self._cond:
            self.started += 1
            seq = self.started
            self.running += 1
            self.peak = max(self.peak, self.running)
            self._cond.wait_for(lambda: self._closed or seq <= self._released, timeout=30)
            self.running -= 1
        return _stats(cache=(CacheRow(f"poll-{seq}", "1", "0", "1B", "0B"),))


async def _until(condition, what: str) -> None:
    """Wait for `condition()`. A slow machine makes this iterate longer
    instead of failing (cassini-g98); the deadline only stops a hang."""
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline, f"never happened: {what}"
        await asyncio.sleep(0.02)


class TestAPollSlowerThanTheRefreshIntervalStillLands:
    """cassini-zih9: a poll that took longer than the refresh interval was
    cancelled by the next tick, and the poll that tick started was cancelled
    by the tick after it. Under load no poll finished, so anything awaiting
    one got WorkerCancelled: tests/test_stats_live.py's refresh test failed
    that way at a load average of 50-110.

    The cancel did not stop the poll either. Cancelling a thread worker only
    abandons the awaitable: the thread runs box_stats() to the end and still
    renders. So the overlapping polls `exclusive=True` was meant to prevent
    ran anyway, one more per tick.

    Driven through the running app, with its own set_interval timer at 50 ms
    and every poll held until that timer has fired over it several times.

    Each test ends with no poll able to land while run_test() tears the
    screen down: its last poll is still held, or the timer is too slow to
    start another. run_test() removes the widgets before it cancels the
    workers (App.run() does the reverse), so a poll landing in that window
    would fail on a widget that is already gone.
    """

    @pytest.mark.asyncio
    async def test_ticks_during_a_slow_poll_neither_cancel_it_nor_start_another(self, monkeypatch):
        polls = _HeldPolls()
        monkeypatch.setattr(stats_app, "box_stats", polls)
        # The timer calls _refresh(), so counting the calls counts the ticks
        # that land while the poll is held. The count calls through.
        refreshes = []
        real_refresh = StatsApp._refresh

        def counted_refresh(self):
            refreshes.append(time.monotonic())
            return real_refresh(self)

        monkeypatch.setattr(StatsApp, "_refresh", counted_refresh)

        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator(), interval=0.05)
        try:
            async with app.run_test():
                worker = app._refresh()
                # on_mount's refresh, this test's, and three ticks over the held poll.
                await _until(lambda: len(refreshes) >= 5, "three timer ticks while the poll was held")
                polls.release(through=1)

                await worker.wait()
                table = app.query_one("#cache", DataTable)
                assert list(table.get_row_at(0))[0] == "poll-1", "the slow poll's result is not on screen"
                assert polls.peak == 1, (
                    f"{polls.peak} polls ran at once: a tick started a poll while another was still out"
                )
                # Skipped, not stopped: once the slow poll lands, the next tick
                # polls again. That poll stays held until the app is gone.
                await _until(lambda: polls.started >= 2, "a poll after the slow one landed")
        finally:
            polls.close()

    @pytest.mark.asyncio
    async def test_a_kill_during_a_poll_is_followed_by_a_poll_that_starts_after_it(self, monkeypatch):
        """'k' polls again so the table shows what the kill did. A poll
        still out when the kill finishes may have read the box before the
        kill, so its answer is not the kill's: the app waits for it to land
        and then polls once more. The long interval keeps the timer out of
        this test, so every poll here is on_mount's or the kill's."""
        polls = _HeldPolls()
        monkeypatch.setattr(stats_app, "box_stats", polls)
        polls_before_kill = []

        def kill_supervisor(observer, mutator, wid, *, run_id=None, force=False):
            polls_before_kill.append(polls.started)
            return kill.Killed(supervisors=(f"{wid}-supervisor",))

        monkeypatch.setattr("cassini.kill.kill_supervisor", kill_supervisor)

        notified = []
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator(), interval=3600)
        try:
            async with app.run_test():
                # on_mount has started its poll, but its thread may not have
                # reached box_stats() yet, which is what the kill below counts.
                # Without this wait a loaded machine runs the kill first.
                await _until(lambda: polls.started == 1, "on_mount's poll reading the box")
                monkeypatch.setattr(app, "notify", lambda *a, **k: notified.append((a, k)))
                run = _run_state("sa-x", "salesagent-1210", "feature/x", running=True, run_id="deadbeef-cafe")
                app._render(_stats(runs={"sa-x:deadbeef-cafe": run}))
                app.query_one("#runs", DataTable).move_cursor(column=0)

                app.action_kill_run()
                await _until(lambda: notified, "the kill's verdict")
                assert polls_before_kill == [1], (
                    f"the kill did not land while on_mount's poll was out: {polls_before_kill}"
                )
                polls.release(through=2)
                await app.workers.wait_for_complete([w for w in app.workers if w.group == "kill"])
                await app.workers.wait_for_complete([w for w in app.workers if w.group == "poll"])

                assert polls.started == 2, f"the kill was followed by {polls.started - 1} polls, not one"
                table = app.query_one("#cache", DataTable)
                assert list(table.get_row_at(0))[0] == "poll-2", (
                    "the table shows the poll that was out during the kill, not the one after it"
                )
        finally:
            polls.close()


class TestAnUnreachableDaemonIsShownNotCrashed:
    """cassini-qay.33's local defence, on the rendering side: box_stats()
    never raises, but the app still has to DO something sensible with a
    snapshot that says so, rather than showing stale-looking zeros with
    no explanation."""

    @pytest.mark.asyncio
    async def test_the_error_replaces_the_host_line(self):
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            app._render(_stats(error="daemon unreachable: ssh timed out"))
            host_text = str(app.query_one("#host", Static).content)
            assert "daemon unreachable" in host_text
            assert "ssh timed out" in host_text

    @pytest.mark.asyncio
    async def test_an_error_quoting_square_brackets_is_shown_verbatim(self):
        """cassini-nwan. A refusal now carries what docker itself said, and
        docker's ssh transport says `command [ssh -o ConnectTimeout=30 -T --
        <host> docker system dial-stdio] has exited`. Handed to the widget as
        a plain str that is MARKUP, the bracketed span fails to parse and the
        banner never appears: found live as an interactive `cassini stats`
        against an unreachable host showing two empty tables and no error."""
        said = "exited 1: command [ssh -o ConnectTimeout=30 -T -- box docker system dial-stdio] has exited"
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app) as pilot:
            app._render(_stats(error=said))
            await pilot.pause()
            host_text = str(app.query_one("#host", Static).render())
            assert "could not reach the daemon" in host_text
            assert "[ssh -o ConnectTimeout=30 -T -- box docker system dial-stdio]" in host_text

    @pytest.mark.asyncio
    async def test_the_cache_table_goes_empty_rather_than_showing_stale_rows(self):
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            app._render(_stats(cache=(CacheRow("Images", "10", "2", "3.2GB", "1.1GB (34%)"),)))
            app._render(_stats(error="daemon unreachable"))
            table = app.query_one("#cache", DataTable)
            assert table.row_count == 0, "a stale row from before the failure was left on screen"

    @pytest.mark.asyncio
    async def test_the_runs_table_goes_empty_rather_than_showing_stale_rows(self):
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            app._render(_stats(runs={"sa-x": _run_state("sa-x", "salesagent-1210", "feature/x", running=True)}))
            app._render(_stats(error="daemon unreachable"))
            table = app.query_one("#runs", DataTable)
            assert len(table.columns) == 0, "a stale run column from before the failure was left on screen"
            assert table.row_count == 0, "stale field rows from before the failure were left on screen"

    @pytest.mark.asyncio
    async def test_recovery_after_an_error_shows_the_normal_view_again(self):
        """The failure must not be sticky — the next successful poll
        should look exactly like nothing ever went wrong."""
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            app._render(_stats(error="daemon unreachable"))
            app._render(_stats(cache=(CacheRow("Images", "10", "2", "3.2GB", "1.1GB (34%)"),)))
            host_text = str(app.query_one("#host", Static).content)
            assert "unreachable" not in host_text
            assert "8" in host_text  # cores, from the normal _stats() fixture
            table = app.query_one("#cache", DataTable)
            assert table.row_count == 1


def test_parse_disk_feeds_the_same_shape_the_widget_renders():
    """One seam, checked end to end: a real df line parses into exactly what
    _disk_line expects, without a test-only intermediate object standing in
    for what parse_disk actually returns."""
    stats = _stats(disk=parse_disk("/dev/sda1  50G  30G  18G  63% /srv\n"))
    assert "18G" in _disk_line(stats)


def _plain(cell) -> str:
    """DataTable cells here are Rich Text objects (top.rows()'s own styled
    cells, rendered as-is) for STATE/SUP/QUIET, plain strings for the rest —
    read either the same way."""
    return cell.plain if hasattr(cell, "plain") else str(cell)


def _run_column(table: DataTable, index: int) -> list[str]:
    """One run's cells in the transposed runs table, top to bottom."""
    return [_plain(c) for c in table.get_column_at(index)]


def _shown_runs(table: DataTable) -> list[str]:
    """Which runs the transposed table shows, left to right, by the poll key
    each column carries."""
    return [column.key.value for column in table.ordered_columns]


class TestTheRunsTable:
    """cassini stats was shipped narrower than cassini top — box health with
    none of "what is my run doing" — and that was the wrong trade (see
    stats.py's module docstring). These pin that the runs table actually
    carries top.py's own per-run decisions, not a re-derived subset."""

    @pytest.mark.asyncio
    async def test_a_running_run_gets_a_column_naming_its_worktree_and_branch(self):
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            run = _run_state("sa-x", "salesagent-1210", "feature/spec-gaps-1210", running=True)
            app._render(_stats(runs={"sa-x": run}))
            table = app.query_one("#runs", DataTable)
            assert _shown_runs(table) == ["sa-x"]
            column = _run_column(table, 0)
            assert "salesagent-1210" in column
            assert "feature/spec-gaps-1210" in column

    @pytest.mark.asyncio
    async def test_a_second_render_replaces_the_runs_table_not_appends_to_it(self):
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            run_a = _run_state("sa-a", "salesagent-a", "branch-a", running=True)
            run_b = _run_state("sa-b", "salesagent-b", "branch-b", running=True)
            app._render(_stats(runs={"sa-a": run_a}))
            app._render(_stats(runs={"sa-b": run_b}))
            table = app.query_one("#runs", DataTable)
            assert _shown_runs(table) == ["sa-b"], f"the runs table grew instead of refreshing: {_shown_runs(table)}"
            assert table.row_count == len(top.LIVE_COLUMNS) - 1, "the field rows were appended, not replaced"
            column = _run_column(table, 0)
            assert "salesagent-b" in column
            assert "salesagent-a" not in column

    @pytest.mark.asyncio
    async def test_a_finished_run_is_hidden_by_default_exactly_as_top_hides_it(self):
        """top.py's own _worth_a_row() decides this — a run this app must
        not second-guess. An exited supervisor with nothing still running
        is residue, filtered from the default view."""
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            finished = _run_state("sa-x", "salesagent-1210", "feature/x", running=False)
            app._render(_stats(runs={"sa-x": finished}))
            table = app.query_one("#runs", DataTable)
            assert len(table.columns) == 0
            assert table.row_count == 0, "field labels were drawn with no run to describe"

    @pytest.mark.asyncio
    async def test_toggle_all_shows_the_finished_run_instantly_without_a_new_poll(self, monkeypatch):
        """cassini-zky: top's own --all is launch-time only, so a run that
        finishes between polls looks identical to nothing having happened.
        The whole point of this key is answering that live, from the last
        snapshot already in hand — no box_stats() call should be needed."""

        def boom():
            raise AssertionError("action_toggle_all triggered a new poll instead of re-rendering self._last")

        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            finished = _run_state("sa-x", "salesagent-1210", "feature/x", running=False)
            app._render(_stats(runs={"sa-x": finished}))
            monkeypatch.setattr(app, "_refresh", boom)

            assert len(app.query_one("#runs", DataTable).columns) == 0
            app.action_toggle_all()
            table = app.query_one("#runs", DataTable)
            assert _shown_runs(table) == ["sa-x"]
            assert "salesagent-1210" in _run_column(table, 0)

            app.action_toggle_all()
            assert len(app.query_one("#runs", DataTable).columns) == 0


def _live(tag: str) -> tuple[str, RunState]:
    """A live run in worktree `salesagent-<tag>`, keyed as the poll keys it:
    `str(model.RunKey(wid, run_id))` (state._group). top.rows() orders runs by
    worktree name, so the tag decides where the run's column lands."""
    wid, run_id = f"sa-{tag}", f"{tag * 8}-{tag}"
    run = _run_state(wid, f"salesagent-{tag}", f"branch-{tag}", running=True, run_id=run_id)
    return str(model.RunKey(wid, run_id)), run


def _recording_kill(recorded: list[tuple[str, str | None]]):
    """Stands in for kill.kill_supervisor (the docker half of the kill) and
    notes which run it was aimed at. kill.kill_run, its verdict, and the
    toast stay real."""

    def kill_supervisor(observer, mutator, wid, *, run_id=None, force=False):
        recorded.append((wid, run_id))
        return kill.Killed(supervisors=(f"{wid}-supervisor",))

    return kill_supervisor


class TestTheRunsTableIsTransposed:
    """cassini-8cd5: the runs table has ten fields and usually two or three
    runs, so it is drawn transposed: one column per run (headed by the run's
    key), one row per field (labelled with the field's name). top.rows()
    still decides which runs show and what every cell says; the renderer only
    re-indexes that answer, and 'the selected run' is the run whose COLUMN the
    cursor is on, found by its poll key rather than by where it sits.

    There is one layout: when the runs are wider than the screen, the table
    scrolls sideways and stays transposed.
    """

    def test_transpose_makes_each_run_a_column_and_each_field_a_row(self):
        ordered, _hidden = top.rows(dict([_live("a"), _live("b")]))
        columns, rows = stats_app.transpose(ordered)

        assert [key for key, _label in columns] == [row["_key"] for row in ordered]
        assert [label for _key, label in columns] == [row["RUN"] for row in ordered]
        assert [field for field, _cells in rows] == list(top.LIVE_COLUMNS[1:])
        for field, cells in rows:
            assert len(cells) == len(ordered)
            assert all(cell is row[field] for cell, row in zip(cells, ordered, strict=True)), (
                f"the {field} row is not top.rows()'s own cells: the renderer re-derived something"
            )

    def test_transposing_no_runs_gives_no_columns_and_no_rows(self):
        assert stats_app.transpose([]) == ([], [])

    @pytest.mark.asyncio
    async def test_the_app_draws_runs_as_columns_and_fields_as_labelled_rows(self):
        key_a, run_a = _live("a")
        key_b, run_b = _live("b")
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator(), interval=3600)
        async with run_settled(app, size=(160, 40)) as pilot:
            app._render(_stats(runs={key_b: run_b, key_a: run_a}))
            await pilot.pause()
            table = app.query_one("#runs", DataTable)

            assert _shown_runs(table) == [key_a, key_b]
            assert [column.label.plain for column in table.ordered_columns] == ["sa-a:aaaaaaaa", "sa-b:bbbbbbbb"]
            assert [row.label.plain for row in table.ordered_rows] == list(top.LIVE_COLUMNS[1:])
            assert table.cursor_type == "column"
            assert _plain(table.get_cell("WORKTREE", key_a)) == "salesagent-a"
            assert _plain(table.get_cell("BRANCH", key_b)) == "branch-b"

    @pytest.mark.asyncio
    async def test_k_kills_the_selected_columns_run_after_a_new_run_shifts_it(self, monkeypatch):
        """Select run b, then a poll brings a run that sorts before it, so b's
        column moves one to the right. 'k' must still kill b: the selection is
        the run, not the position."""
        recorded: list[tuple[str, str | None]] = []
        monkeypatch.setattr("cassini.kill.kill_supervisor", _recording_kill(recorded))
        key_0, run_0 = _live("0")
        key_a, run_a = _live("a")
        key_b, run_b = _live("b")

        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator(), interval=3600)
        async with run_settled(app, size=(160, 40)) as pilot:
            app._render(_stats(runs={key_a: run_a, key_b: run_b}))
            await pilot.pause()
            table = app.query_one("#runs", DataTable)
            await pilot.press("right")
            assert _shown_runs(table)[table.cursor_column] == key_b

            app._render(_stats(runs={key_0: run_0, key_a: run_a, key_b: run_b}))
            await pilot.pause()
            assert _shown_runs(table) == [key_0, key_a, key_b]
            assert _shown_runs(table)[table.cursor_column] == key_b, "the cursor stayed on the position, not the run"

            await pilot.press("k")
            await app.workers.wait_for_complete([w for w in app.workers if w.group == "kill"])

        assert recorded, "'k' on a selected column never reached the kill"
        assert recorded[0] == ("sa-b", "bbbbbbbb-b"), f"'k' killed {recorded[0]}, not the selected run b"

    @pytest.mark.asyncio
    async def test_runs_wider_than_the_screen_stay_transposed_and_k_reaches_an_off_screen_column(self, monkeypatch):
        """Six runs do not fit 80 columns. The table stays one column per run,
        on every poll and after a resize, and scrolls sideways; moving the
        cursor to the last run's column and pressing 'k' kills that run."""
        recorded: list[tuple[str, str | None]] = []
        monkeypatch.setattr("cassini.kill.kill_supervisor", _recording_kill(recorded))
        runs = dict(_live(tag) for tag in "abcdef")
        ordered, _hidden = top.rows(runs)
        key_f = _live("f")[0]

        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator(), interval=3600)
        async with run_settled(app, size=(80, 40)) as pilot:
            app._render(_stats(runs=runs))
            await pilot.pause()
            table = app.query_one("#runs", DataTable)
            assert table.virtual_size.width > table.size.width, "test setup: six runs must overflow 80 columns"
            assert _shown_runs(table) == [row["_key"] for row in ordered]
            assert table.cursor_type == "column"

            await pilot.press(*["right"] * 5)
            assert _shown_runs(table)[table.cursor_column] == key_f
            assert table.scroll_x > 0, "the cursor reached a column past the right edge without the table scrolling"

            app._render(_stats(runs=runs))
            await pilot.resize_terminal(60, 40)
            await pilot.pause()
            assert table.cursor_type == "column", "a narrower screen changed the layout"
            assert _shown_runs(table)[table.cursor_column] == key_f, "a re-render or resize lost the selected run"

            await pilot.press("k")
            await app.workers.wait_for_complete([w for w in app.workers if w.group == "kill"])

        assert recorded and recorded[0] == ("sa-f", "ffffffff-f"), f"'k' on the last column killed {recorded}"

    @pytest.mark.asyncio
    async def test_a_moves_the_cursor_to_the_first_revealed_run_and_back(self):
        """cassini-r8zb: the finished run 'a' reveals sorts past six live runs,
        so its column is off an 80-column screen. 'a' moves the cursor to it,
        which scrolls it into view; 'a' again hides it and returns the cursor
        to the run it was on."""
        runs = dict(_live(tag) for tag in "abcdef")
        finished_key = str(model.RunKey("sa-z", "zzzzzzzz-z"))
        runs[finished_key] = _run_state("sa-z", "salesagent-z", "branch-z", running=False, run_id="zzzzzzzz-z")
        key_b = _live("b")[0]

        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator(), interval=3600)
        async with run_settled(app, size=(80, 40)) as pilot:
            app._render(_stats(runs=runs))
            await pilot.pause()
            table = app.query_one("#runs", DataTable)
            assert finished_key not in _shown_runs(table), "test setup: the finished run must be hidden by default"
            await pilot.press("right")
            assert _shown_runs(table)[table.cursor_column] == key_b

            await pilot.press("a")
            await pilot.pause()
            assert _shown_runs(table)[table.cursor_column] == finished_key, "'a' left the cursor off the revealed run"
            assert table.scroll_x > 0, "the revealed run's column was not scrolled into view"

            await pilot.press("a")
            await pilot.pause()
            assert finished_key not in _shown_runs(table)
            assert _shown_runs(table)[table.cursor_column] == key_b, "hiding the runs did not return the cursor"

    @pytest.mark.asyncio
    async def test_k_with_no_runs_says_no_run_is_selected(self, monkeypatch):
        recorded: list[tuple[str, str | None]] = []
        monkeypatch.setattr("cassini.kill.kill_supervisor", _recording_kill(recorded))
        notified = []
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator(), interval=3600)
        async with run_settled(app) as pilot:
            monkeypatch.setattr(app, "notify", lambda *a, **k: notified.append((a, k)))
            app._render(_stats())
            await pilot.press("k")
            await pilot.pause()

        assert not recorded
        assert notified and "no run selected" in str(notified[-1][0][0])


class TestTheKillDoesNotFreezeTheEventLoop:
    """cassini-u39: the per-row 'k' action's docker call
    (lifecycle.kill_supervisor) is the same class of blocking subprocess I/O
    as box_stats() (TestThePollDoesNotFreezeTheEventLoop, above) — ps -q then
    rm -f, shelled out over the same ssh/DOCKER_HOST-remote transport. It
    must run through self.run_worker(thread=True), not directly on the
    asyncio loop textual uses for input handling and rendering, or a
    keypress landing mid-kill is not even READ until the kill returns.

    Proven the same way as the poll test: a fabricated slow
    lifecycle.kill_supervisor (deterministic, not real network timing) —
    a trivial async action (Pilot.pause) must complete quickly WHILE the
    slow kill is in flight in the background.
    """

    @pytest.mark.asyncio
    async def test_a_trivial_ui_action_stays_fast_while_a_slow_kill_runs(self, monkeypatch):
        import time

        def slow_kill_supervisor(observer, mutator, wid, *, run_id=None, force=False):
            time.sleep(1.5)
            # A real kill_supervisor() always returns a Killed (cassini-21hq,
            # pinned by TestKillFailureIsNotSilent's own comment below) --
            # not a bare list. This test only exercises timing/threading, but
            # cassini-0xop's _kill_and_notify() now reads killed.supervisors
            # directly (not just len()/truthiness) to word a leftover-only
            # cleanup correctly, so the mock must match the real contract.
            return kill.Killed(supervisors=(wid,))

        # Patched at its DEFINITION module, cassini.lifecycle, not at
        # cassini.stats_app — the design's own action_kill_run() calls it as
        # `kill.kill_supervisor(daemon.observer(), daemon.mutator(), ...)` (cassini-u39's Refined
        # Implementation Plan, step 8), so this is the seam that actually
        # narrows regardless of how stats_app imports the lifecycle module.
        monkeypatch.setattr("cassini.kill.kill_supervisor", slow_kill_supervisor)

        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app) as pilot:
            run = _run_state("sa-x", "salesagent-1210", "feature/x", running=True, run_id="deadbeef-cafe")
            app._render(_stats(runs={"sa-x:deadbeef-cafe": run}))
            table = app.query_one("#runs", DataTable)
            table.move_cursor(column=0)

            app.action_kill_run()  # kicks off the 1.5s "kill" in the background
            # Grabbed right away — run_worker() registers into app.workers
            # synchronously, before anything has had a chance to run.
            kill_workers = [w for w in app.workers if w.group == "kill"]
            assert kill_workers, "action_kill_run() did not start a 'kill' worker"
            await pilot.pause()
            # cassini-g98: prove the loop was not blocked by ORDER, not by
            # a stopwatch. A trivial UI action (Pilot.pause) completing
            # while the slow kill is demonstrably still in flight is true
            # on any machine at any load; a blocked loop could not satisfy
            # it either, since pilot.pause() itself would never return.
            assert not kill_workers[0].is_finished, (
                "the slow kill already finished before a trivial UI action landed — "
                "the event loop is blocked on kill_supervisor() again"
            )
            # Let the slow kill's own worker finish before the test tears the
            # app down, exactly as TestThePollDoesNotFreezeTheEventLoop does
            # for _refresh()'s "poll" group — this one is group="kill"
            # (design step 8: a SEPARATE group from "poll", not exclusive).
            await app.workers.wait_for_complete(kill_workers)


class TestCursorSurvivesAPollTick:
    """cassini-u39's architect review, the MEDIUM finding that turned the
    original plan NEEDS_REFINEMENT: DataTable.clear() — which _render()
    calls unconditionally on every poll tick — resets cursor_coordinate to
    (0, 0) (installed textual 8.2.8, _data_table.py:1600-1601). Reading the
    cursor "synchronously" at keypress time does not protect against this:
    it reads a coordinate a poll tick's own clear() call just reset, not the
    row the user actually selected.

    Select row 3, a tick lands between the selection and the keypress,
    press 'k' — the top run dies instead. That is the Core Invariant
    violation this whole atom exists to prevent, with no confirmation step
    in front of it.

    This test needs NO kill action at all to fail: it pins _render()'s own
    EXISTING clear()-then-rebuild behavior, which is real today. It should
    fail with a genuine assertion mismatch (cursor moved to the wrong row),
    not a collection/AttributeError — proof this is the bug the plan's
    refinement (step 5: capture the row_key before clear(), restore it via
    get_row_index()+move_cursor() after the rebuild) actually needs to fix.
    """

    @pytest.mark.asyncio
    async def test_the_cursor_stays_on_the_same_run_across_a_render(self):
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            run_a = _run_state("sa-a", "salesagent-a", "branch-a", running=True, run_id="aaaaaaaa-1111")
            run_b = _run_state("sa-b", "salesagent-b", "branch-b", running=True, run_id="bbbbbbbb-2222")
            # top.rows() sorts by (worktree, started_at) — deterministic
            # across two calls with unchanged data (top.py:_rank's own
            # docstring: "two polls of an unchanged box rank identically").
            # "salesagent-b" sorts after "salesagent-a", so it lands in column 1.
            stats = _stats(runs={"sa-a:aaaaaaaa-1111": run_a, "sa-b:bbbbbbbb-2222": run_b})
            app._render(stats)

            table = app.query_one("#runs", DataTable)
            assert len(table.columns) == 2, f"expected two distinct-worktree columns, got {len(table.columns)}"
            table.move_cursor(column=1)
            selected_before = _run_column(table, table.cursor_column)
            assert "salesagent-b" in selected_before, (
                f"test setup is wrong: column 1 was not salesagent-b before the tick: {selected_before!r}"
            )

            # A LATER poll tick handing _render() a fresh snapshot — exactly
            # what set_interval's real _refresh()/_poll_and_render() does
            # every 5s. Same two runs: nothing about the DATA changed, only
            # that a render happened again.
            app._render(stats)

            selected_after = _run_column(table, table.cursor_column)
            assert "salesagent-b" in selected_after, (
                f"the cursor moved off the selected run's column after a poll tick: now on "
                f"{selected_after!r} at column {table.cursor_column} — DataTable.clear() reset "
                "cursor_coordinate to (0, 0) and _render() did not restore the selection. "
                "A 'k' press landing here would kill the WRONG run."
            )


class TestKillFailureIsNotSilent:
    """cassini-u39's architect review: a Textual thread worker's exception is
    captured on the Worker object and is NOT surfaced to the user by
    default — a failed kill with no notify() call reads as success on
    screen. kill_supervisor can also return an empty `Killed` (nothing
    matched — the run already finished between polls), which is equally
    silent if nothing says so.
    """

    @pytest.mark.asyncio
    async def test_an_exception_from_kill_supervisor_produces_an_error_toast(self, monkeypatch):
        def boom(observer, mutator, wid, *, run_id=None, force=False):
            raise RuntimeError("daemon hiccup")

        monkeypatch.setattr("cassini.kill.kill_supervisor", boom)

        notified = []
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            monkeypatch.setattr(app, "notify", lambda *a, **k: notified.append((a, k)))
            run = _run_state("sa-x", "salesagent-1210", "feature/x", running=True, run_id="deadbeef-cafe")
            app._render(_stats(runs={"sa-x:deadbeef-cafe": run}))
            table = app.query_one("#runs", DataTable)
            table.move_cursor(column=0)

            app.action_kill_run()
            kill_workers = [w for w in app.workers if w.group == "kill"]
            await app.workers.wait_for_complete(kill_workers)

            assert notified, "kill_supervisor raised and no notify() was called — a failed kill reads as success"
            message = str(notified[-1][0][0]).lower()
            assert "kill failed" in message or "daemon hiccup" in message, (
                f"the failure notify() did not name the error: {notified!r}"
            )
            severity = notified[-1][1].get("severity")
            assert severity == "error", f"a failed kill notify() was not severity='error': {notified[-1]!r}"

    @pytest.mark.asyncio
    async def test_a_failure_quoting_square_brackets_still_renders_as_a_toast(self, monkeypatch):
        """cassini-nwan, the banner's sibling: a refused daemon handshake now
        quotes docker's own `command [ssh -o ... dial-stdio] has exited`, and
        a toast parses its message as markup unless told not to. The call the
        app makes is captured, then rendered through textual's REAL Toast --
        the parse is what fails, and a headless run never mounts one."""
        from textual.notifications import Notification
        from textual.widgets._toast import Toast

        said = "command [ssh -o ConnectTimeout=30 -T -- box docker system dial-stdio] has exited"

        def boom(observer, mutator, wid, *, run_id=None, force=False):
            raise RuntimeError(said)

        monkeypatch.setattr("cassini.kill.kill_supervisor", boom)

        notified = []
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            monkeypatch.setattr(app, "notify", lambda *a, **k: notified.append((a, k)))
            run = _run_state("sa-x", "salesagent-1210", "feature/x", running=True, run_id="deadbeef-cafe")
            app._render(_stats(runs={"sa-x:deadbeef-cafe": run}))
            app.query_one("#runs", DataTable).move_cursor(column=0)

            app.action_kill_run()
            await app.workers.wait_for_complete([w for w in app.workers if w.group == "kill"])

        assert notified, "kill_supervisor raised and no notify() was called"
        (message,), kwargs = notified[-1]
        toast = Toast(Notification(message, severity=kwargs["severity"], markup=kwargs.get("markup", True)))
        assert said in str(toast.render())

    @pytest.mark.asyncio
    async def test_an_empty_result_from_kill_supervisor_warns_it_found_nothing(self, monkeypatch):
        # A real kill_supervisor() always returns a Killed (cassini-21hq gave
        # it a `still_live` field the TUI must now read, cassini-vqwp) — not
        # a bare list. still_live defaults to False, so this pins the
        # genuinely-quiet case: nothing matched AND the wid is not still
        # occupying the daemon.
        monkeypatch.setattr(
            "cassini.kill.kill_supervisor", lambda observer, mutator, wid, *, run_id=None, force=False: kill.Killed()
        )

        notified = []
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            monkeypatch.setattr(app, "notify", lambda *a, **k: notified.append((a, k)))
            run = _run_state("sa-x", "salesagent-1210", "feature/x", running=True, run_id="deadbeef-cafe")
            app._render(_stats(runs={"sa-x:deadbeef-cafe": run}))
            table = app.query_one("#runs", DataTable)
            table.move_cursor(column=0)

            app.action_kill_run()
            kill_workers = [w for w in app.workers if w.group == "kill"]
            await app.workers.wait_for_complete(kill_workers)

            assert notified, (
                "kill_supervisor found nothing to kill and no notify() was called — silence reads as success"
            )
            message = str(notified[-1][0][0]).lower()
            assert "nothing to kill" in message or "already gone" in message, (
                f"the empty-result notify() did not say nothing was found: {notified!r}"
            )
            severity = notified[-1][1].get("severity")
            assert severity == "warning", f"an empty-result kill notify() was not severity='warning': {notified[-1]!r}"

    @pytest.mark.asyncio
    async def test_a_still_live_result_gets_its_own_distinct_warning(self, monkeypatch):
        """cassini-vqwp: stats_app.py's TUI 'k' key shared cassini-21hq's
        exact blind spot -- an empty `Killed.supervisors` alone was read as
        an unconditional "nothing to kill", even when `still_live` says a
        supervisor this call's own scope missed (or an orphaned run with no
        supervisor at all) is genuinely still occupying the daemon. This
        must get the same distinct, loud wording `cassini kill` (main.py,
        6b5eabb) gives it -- never fall through to the ordinary "already
        gone?" message, which reads as a clean no-op.
        """
        monkeypatch.setattr(
            "cassini.kill.kill_supervisor",
            lambda observer, mutator, wid, *, run_id=None, force=False: kill.Killed(still_live=True),
        )

        notified = []
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            monkeypatch.setattr(app, "notify", lambda *a, **k: notified.append((a, k)))
            run = _run_state("sa-x", "salesagent-1210", "feature/x", running=True, run_id="deadbeef-cafe")
            app._render(_stats(runs={"sa-x:deadbeef-cafe": run}))
            table = app.query_one("#runs", DataTable)
            table.move_cursor(column=0)

            app.action_kill_run()
            kill_workers = [w for w in app.workers if w.group == "kill"]
            await app.workers.wait_for_complete(kill_workers)

            assert notified, "still_live=True produced no notify() call at all"
            message = str(notified[-1][0][0]).lower()
            assert "still" in message and ("live" in message or "in flight" in message), (
                f"still_live=True produced no distinct liveness warning: {notified!r}"
            )
            assert "already gone" not in message, (
                "the still-live case must not reuse the ordinary no-op's wording -- "
                f"that is exactly the ambiguity cassini-21hq/cassini-vqwp remove: {notified!r}"
            )
            severity = notified[-1][1].get("severity")
            assert severity == "warning", f"a still-live kill notify() was not severity='warning': {notified[-1]!r}"

    @pytest.mark.asyncio
    async def test_a_leftover_only_cleanup_is_reported_as_success_not_nothing_to_kill(self, monkeypatch):
        """cassini-myky/cassini-0xop: Killed.__bool__ was bool(supervisors)
        alone, so a kill that found no supervisor of ITS OWN scope but DID
        remove real leftover compose-stack containers/resources (killed.removed
        non-empty) fell through to the ordinary 'nothing to kill (already
        gone?)' warning here -- misreporting a genuine, successful cleanup as
        a no-op. Reproduces main.py kill()'s exact cassini-myky shape, at
        stats_app's own TUI kill handler.
        """
        monkeypatch.setattr(
            "cassini.kill.kill_supervisor",
            lambda observer, mutator, wid, *, run_id=None, force=False: kill.Killed(removed=("net1", "vol1")),
        )

        notified = []
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            monkeypatch.setattr(app, "notify", lambda *a, **k: notified.append((a, k)))
            run = _run_state("sa-x", "salesagent-1210", "feature/x", running=True, run_id="deadbeef-cafe")
            app._render(_stats(runs={"sa-x:deadbeef-cafe": run}))
            table = app.query_one("#runs", DataTable)
            table.move_cursor(column=0)

            app.action_kill_run()
            kill_workers = [w for w in app.workers if w.group == "kill"]
            await app.workers.wait_for_complete(kill_workers)

            assert notified, "a leftover-only cleanup produced no notify() call at all"
            message = str(notified[-1][0][0]).lower()
            assert "nothing to kill" not in message and "already gone" not in message, (
                f"a real cleanup (removed non-empty) was reported as a no-op: {notified!r}"
            )
            severity = notified[-1][1].get("severity")
            assert severity not in ("error", "warning"), (
                f"a successful leftover-only cleanup was reported as a failure/warning: {notified[-1]!r}"
            )


class TestTheTuiKillRePollsBeforeReportingSuccess:
    """cassini-5kxe: the TUI's 'k' key reported success off `killed.supervisors`
    alone and never asked again whether the worktree had actually stopped
    reading as in flight -- the identical defect cassini-souh fixed for
    `cassini kill`, which now re-polls (`state.run_work_still_live`) and
    escalates until the wid genuinely reads quiet.

    The reported sequence for souh was: "killed supervisor f564073741f4", and
    `cassini run --fail-if-running` still refusing seconds later with no run
    launched in between. A SIGKILL is what creates the leftover --
    run_all_tests.sh's `trap cleanup EXIT` never fires -- and those compose
    containers carry no run-id label, so only an UNSCOPED query can reach
    them. A scoped kill therefore genuinely removes a supervisor and
    genuinely leaves running work behind, which is the case a report keyed on
    `supervisors` alone cannot see.

    Driven headless: `state.is_live` is patched at its DEFINITION module, the
    same seam these tests already use for `lifecycle.kill_supervisor`, so
    these assert behavior rather than any one spelling of the re-poll.
    """

    @staticmethod
    def _select_the_only_run(app) -> None:
        run = _run_state("sa-x", "salesagent-1210", "feature/x", running=True, run_id="deadbeef-cafe")
        app._render(_stats(runs={"sa-x:deadbeef-cafe": run}))
        app.query_one("#runs", DataTable).move_cursor(column=0)

    @pytest.mark.asyncio
    async def test_a_kill_that_left_work_running_is_not_reported_as_success(self, monkeypatch):
        """The bug itself: supervisors non-empty, wid still live afterwards."""
        monkeypatch.setattr(
            "cassini.kill.kill_supervisor",
            lambda observer, mutator, wid, *, run_id=None, force=False: kill.Killed(supervisors=("f564073741f4",)),
        )
        # The worktree goes on reading as in flight no matter how often it is
        # asked -- the escalation cannot rescue this one, so the final report
        # is the whole of what this test pins.
        monkeypatch.setattr("cassini.state.is_live", lambda observer, wid, *, kind=None: True)

        notified = []
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            monkeypatch.setattr(app, "notify", lambda *a, **k: notified.append((a, k)))
            self._select_the_only_run(app)

            app.action_kill_run()
            await app.workers.wait_for_complete([w for w in app.workers if w.group == "kill"])

            assert notified, "the kill produced no notify() call at all"
            message = str(notified[-1][0][0]).lower()
            assert "still" in message and ("live" in message or "in flight" in message), (
                f"a kill that removed a supervisor but left the worktree reading as in flight "
                f"reported plain success -- cassini-souh's exact defect, one command over: {notified!r}"
            )
            assert notified[-1][1].get("severity") == "warning", (
                f"a kill that did not actually stop the run was not flagged: {notified[-1]!r}"
            )

    @pytest.mark.asyncio
    async def test_a_scoped_kill_that_left_work_running_escalates_unscoped(self, monkeypatch):
        """cassini-souh's own remedy, reused: drop the run_id scope and try
        once more, because the leftover compose containers carry no run-id
        label and only the unscoped query can reach them at all."""
        calls = []

        def recording_kill(observer, mutator, wid, *, run_id=None, force=False):
            calls.append(run_id)
            return kill.Killed(supervisors=("f564073741f4",)) if run_id else kill.Killed(removed=("gw3",))

        monkeypatch.setattr("cassini.kill.kill_supervisor", recording_kill)
        # Live on the first re-poll, quiet once the unscoped sweep has run --
        # the sequence that makes the escalation the thing that fixed it.
        answers = iter([True, False])
        monkeypatch.setattr("cassini.state.is_live", lambda observer, wid, *, kind=None: next(answers, False))

        notified = []
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            monkeypatch.setattr(app, "notify", lambda *a, **k: notified.append((a, k)))
            self._select_the_only_run(app)

            app.action_kill_run()
            await app.workers.wait_for_complete([w for w in app.workers if w.group == "kill"])

            assert calls == ["deadbeef-cafe", None], (
                f"the TUI did not escalate to an unscoped kill after the scoped one left work "
                f"running -- kill_supervisor run_id scopes were {calls!r}"
            )
            message = str(notified[-1][0][0]).lower()
            assert "still" not in message, (
                f"the escalation cleared the worktree, but the report still called it in flight: {notified!r}"
            )
            assert notified[-1][1].get("severity") not in ("error", "warning"), (
                f"a kill whose escalation genuinely worked was reported as a failure: {notified[-1]!r}"
            )

    @pytest.mark.asyncio
    async def test_a_kill_that_genuinely_worked_still_reads_as_plain_success(self, monkeypatch):
        """The re-poll must not turn every successful kill into a warning, and
        must not escalate when there is nothing left to escalate against."""
        calls = []

        def recording_kill(observer, mutator, wid, *, run_id=None, force=False):
            calls.append(run_id)
            return kill.Killed(supervisors=("f564073741f4",))

        monkeypatch.setattr("cassini.kill.kill_supervisor", recording_kill)
        monkeypatch.setattr("cassini.state.is_live", lambda observer, wid, *, kind=None: False)

        notified = []
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            monkeypatch.setattr(app, "notify", lambda *a, **k: notified.append((a, k)))
            self._select_the_only_run(app)

            app.action_kill_run()
            await app.workers.wait_for_complete([w for w in app.workers if w.group == "kill"])

            assert calls == ["deadbeef-cafe"], f"a kill that worked was escalated anyway: {calls!r}"
            assert notified, "a successful kill produced no notify() call at all"
            message = str(notified[-1][0][0]).lower()
            assert "killed" in message, f"a successful kill no longer says so: {notified!r}"
            assert notified[-1][1].get("severity") not in ("error", "warning"), (
                f"a genuinely successful kill was reported as a failure: {notified[-1]!r}"
            )

    @pytest.mark.asyncio
    async def test_a_spared_sibling_run_is_not_reported_as_a_failed_kill(self, monkeypatch):
        """cassini-gm1's guard, mirrored from main.py kill()'s own final check:
        a conflicting sibling run this kill deliberately never touched keeps
        the wid live, and reddening the kill over it would be a false failure.
        """
        # A model.Member, the type Killed.conflicts holds and containers_for
        # returns. This was an Observation, which the handler never read field
        # by field until it began naming the spared stack (cassini-zz1l).
        member = model.Member(
            id="sibling01",
            reach=model.Reach.LABEL,
            running=True,
            run_id="0000-sibling",
            workdir=f"{model.RUN_ROOT}/sa-x",
            role=labels.Role.SUPERVISOR,
        )
        calls = []

        def recording_kill(observer, mutator, wid, *, run_id=None, force=False):
            calls.append(run_id)
            return kill.Killed(supervisors=("f564073741f4",), conflicts=(member,))

        monkeypatch.setattr("cassini.kill.kill_supervisor", recording_kill)
        monkeypatch.setattr("cassini.state.is_live", lambda observer, wid, *, kind=None: True)

        notified = []
        app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
        async with run_settled(app):
            monkeypatch.setattr(app, "notify", lambda *a, **k: notified.append((a, k)))
            self._select_the_only_run(app)

            app.action_kill_run()
            await app.workers.wait_for_complete([w for w in app.workers if w.group == "kill"])

            assert calls == ["deadbeef-cafe"], (
                f"a deliberately-spared sibling run was swept up by an escalation: {calls!r}"
            )
            message = str(notified[-1][0][0]).lower()
            assert "still" not in message, (
                f"a live sibling this kill was never meant to touch was reported as a failed kill: {notified!r}"
            )


class TestTheTuiRendersTheKillsOneVerdict:
    """cassini-zz1l: the 'k' key renders `kill.Killed.verdict`, the record
    `cassini kill` renders too, and chooses only the channel (one toast, its
    severity). It used to build its own sentences from the kill result and from
    the row's kind, and it never said which stack it had deliberately spared."""

    _SIBLING = model.Member(
        id="zzz999",
        reach=model.Reach.LABEL,
        running=True,
        run_id="0000-sibling",
        workdir=f"{model.SLICE_ROOT}/sa-x",
        role=labels.Role.SLICE,
    )

    @staticmethod
    async def _kill_the_only_run(app, notified, monkeypatch) -> None:
        monkeypatch.setattr(app, "notify", lambda *a, **k: notified.append((a, k)))
        run = _run_state("sa-x", "salesagent-1210", "feature/x", running=True, run_id="deadbeef-cafe")
        app._render(_stats(runs={"sa-x:deadbeef-cafe": run}))
        app.query_one("#runs", DataTable).move_cursor(column=0)
        app.action_kill_run()
        await app.workers.wait_for_complete([w for w in app.workers if w.group == "kill"])

    @pytest.mark.asyncio
    async def test_the_toast_reports_the_stack_the_kill_spared(self, monkeypatch):
        monkeypatch.setattr(
            "cassini.kill.kill_supervisor",
            lambda observer, mutator, wid, *, run_id=None, force=False: kill.Killed(
                supervisors=("f564073741f4",), conflicts=(self._SIBLING,)
            ),
        )
        notified = []
        async with run_settled(StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())) as pilot:
            await self._kill_the_only_run(pilot.app, notified, monkeypatch)

        message = str(notified[-1][0][0])
        assert "spared" in message and "SLICE" in message and "0000-sibling" in message, (
            f"the TUI kill did not say which stack it deliberately left running: {notified!r}"
        )

    @pytest.mark.asyncio
    async def test_the_toast_is_the_verdict_cassini_kill_prints(self, monkeypatch):
        """Every sentence of the record, in order, and nothing the record did not say."""
        result = kill.Killed(supervisors=("f564073741f4",), removed=("gw3",), conflicts=(self._SIBLING,))
        monkeypatch.setattr(
            "cassini.kill.kill_supervisor", lambda observer, mutator, wid, *, run_id=None, force=False: result
        )
        notified = []
        async with run_settled(StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())) as pilot:
            await self._kill_the_only_run(pilot.app, notified, monkeypatch)

        expected = kill.Killed(
            wid="sa-x", supervisors=("f564073741f4",), removed=("gw3",), conflicts=(self._SIBLING,)
        ).verdict
        (message,), kwargs = notified[-1]
        assert message == "\n".join(text for _tone, text in expected.lines)
        assert kwargs.get("severity") == "warning", "a spared stack is said as a warning, as `cassini kill` says it"
        assert kwargs.get("markup") is False, "the verdict quotes ids and paths; it must not be parsed as markup"

    @pytest.mark.asyncio
    async def test_a_scoped_kill_that_found_nothing_while_live_retries_unscoped(self, monkeypatch):
        """cassini-fca5's fallback, which `cassini kill` ran and the TUI did not:
        the scope can be stale while the work is not gone, and nothing
        conflicts, so the one kill procedure tries once more without it."""
        calls = []

        def recording_kill(observer, mutator, wid, *, run_id=None, force=False):
            calls.append(run_id)
            return kill.Killed(still_live=True) if run_id else kill.Killed(removed=("gw3",))

        monkeypatch.setattr("cassini.kill.kill_supervisor", recording_kill)
        notified = []
        async with run_settled(StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())) as pilot:
            await self._kill_the_only_run(pilot.app, notified, monkeypatch)

        assert calls == ["deadbeef-cafe", None], f"the TUI kill did not fall back to the unscoped kill: {calls!r}"
        assert "removed its leftover compose stack" in str(notified[-1][0][0]), notified


class TestNonInteractiveInvocationsNeverLaunchTheInteractiveApp:
    """cassini-2kn / cassini-10d: with no real tty, no keypress can ever
    reach the app -- App.run()'s set_interval keeps polling every --interval
    seconds forever with nothing able to stop it. Confirmed live: a detached
    instance ran 15h15m at 100% CPU, and a non-tty agent-harness invocation
    separately rendered raw ANSI into captured stdout and exited 144. Falling
    back to the same JSON snapshot --once already prints removes the failure
    mode outright, in both directions (stdout, stdin) -- a real terminal
    needs both, and stdin is specifically what 'q' would have to arrive on.
    """

    def test_a_non_tty_stdout_prints_json_instead_of_launching_the_app(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["cassini stats"])
        monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(stats_app, "box_stats", lambda observer: _stats())
        launched = []
        monkeypatch.setattr(stats_app.StatsApp, "run", lambda self: launched.append(True))

        stats_app.main(capabilities.observer(), capabilities.mutator())

        assert not launched, "the interactive app was launched despite a non-tty stdout"
        out = capsys.readouterr().out
        assert '"host"' in out and '"cache"' in out, f"expected a JSON snapshot, got: {out!r}"

    def test_a_non_tty_stdin_also_prints_json_instead_of_launching_the_app(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["cassini stats"])
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
        monkeypatch.setattr(stats_app, "box_stats", lambda observer: _stats())
        launched = []
        monkeypatch.setattr(stats_app.StatsApp, "run", lambda self: launched.append(True))

        stats_app.main(capabilities.observer(), capabilities.mutator())

        assert not launched, "the interactive app was launched despite a non-tty stdin"
        out = capsys.readouterr().out
        assert '"host"' in out and '"cache"' in out, f"expected a JSON snapshot, got: {out!r}"

    def test_a_real_tty_still_launches_the_interactive_app(self, monkeypatch):
        """The fix must not swallow the genuine interactive case."""
        monkeypatch.setattr(sys, "argv", ["cassini stats"])
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(stats_app, "termios", stats_app.termios)  # real termios; tcgetattr may still raise
        launched = []
        monkeypatch.setattr(stats_app.StatsApp, "run", lambda self: launched.append(True))

        stats_app.main(capabilities.observer(), capabilities.mutator())

        assert launched, "a genuinely interactive tty no longer launches the app"
