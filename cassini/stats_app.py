"""The textual rendering harness for `cassini stats`, and its CLI entry.

Split from stats.py on purpose: that module's `box_stats()`/`as_json()` are
plain functions over data, importable and testable with no terminal, no
textual import, at all. This module is the one place a widget touches a
screen, and it stays thin — render what `box_stats()` already decided,
nothing more.

`main()` lives HERE rather than in stats.py for a structural reason, not a
style one: stats.py cannot import this module (for the interactive path)
while this module imports stats.py (for the data) — that is a cycle, and
tests/test_import_boundaries.py's AST walk catches it regardless of the
import being deferred inside a function. One direction only: this module
depends on stats.py, never the reverse.

The runs table is drawn TRANSPOSED (cassini-8cd5): one column per run, headed
by the run's key, and one row per field, labelled with the field's name. It
has ten fields and usually two or three runs, and a wide table of three rows
was hard to follow. `transpose()` only re-indexes what `top.rows()` returned:
which runs show, in what order, and what every cell says stay top.py's
decisions. The column cursor selects a run, and 'k' acts on the run whose
column is selected, found by its poll key (`str(model.RunKey(wid, run_id))`,
the key `top.rows()` hands back as `_key`), never by where the column sits.

There is one layout. When the runs are wider than the screen, the table
scrolls sideways (DataTable's own horizontal scroll) with the field labels
fixed on the left; the data is the same at any width, so the view is too.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import termios
import threading
from types import FrameType

from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Vertical
from textual.widgets import DataTable, Footer, Header, Static
from textual.widgets.data_table import CellDoesNotExist, ColumnDoesNotExist
from textual.worker import Worker, WorkerCancelled

from cassini import daemon, runtime
from cassini import kill as kill_mod
from cassini.stats import BoxStats, as_json, box_stats
from cassini.top import LIVE_COLUMNS as RUN_COLUMNS
from cassini.top import rows as run_rows

# Upstream Textual defect (textual==8.2.8, drivers/linux_driver.py):
# start_application_mode() unconditionally creates a new writer+input thread
# pair on every call, with no check for one already running, and
# _sigcont_application resumes on ANY SIGCONT — including one that never went
# through this driver's own SIGTSTP-mediated teardown. A raw, externally-
# delivered SIGSTOP (bypasses SIGTSTP entirely; it cannot be caught) followed
# by SIGCONT abandons the still-alive old thread pair and starts a second one
# on top of it — confirmed live-reproduced (cassini-2ap): each such cycle
# leaks one more 'textual-output' + one more 'textual-input' thread, until
# two output threads end up permanently deadlocked on the same lock, and the
# app stops updating and stops responding to input, silently, for as long as
# the process lives.
_DRIVER_THREAD_NAMES = ("textual-output", "textual-input")

# The tty's ORIGINAL (pre-raw-mode) termios settings, captured in main()
# before App.run() ever touches the terminal. Module-level rather than an
# App attribute: the SIGCONT handler that restores it is registered from
# on_mount() (see StatsApp.on_mount()'s own comment for why it must be
# there, not main()), and by then the driver has already put the tty into
# raw mode — capturing "the state to restore to" has to happen strictly
# earlier than that, or it would just capture raw mode and restore into it.
_original_termios: list | None = None


def capture_terminal() -> None:
    """Capture pre-raw tty settings for a Textual app's resume watchdog."""
    global _original_termios
    try:
        _original_termios = termios.tcgetattr(sys.stdout.fileno())
    except termios.error:
        _original_termios = None


# The field that heads each run's column in the transposed table: the run's key
# (top._run_cell), which names the run the column is about.
_HEADER_FIELD = "RUN"

# The fields drawn as rows of the transposed table, in top.rows()'s order.
_ROW_FIELDS = tuple(field for field in RUN_COLUMNS if field != _HEADER_FIELD)


def transpose(ordered: list[dict]) -> tuple[list[tuple[str, str]], list[tuple[str, list[object]]]]:
    """`top.rows()`'s list, re-indexed: one column per run, one row per field.

    Returns the columns as `(poll key, RUN cell)` pairs and the rows as
    `(field, cells)` pairs, one cell per run in column order. The cells are
    `top.rows()`'s own objects, styles included; nothing here decides what a
    cell says.
    """
    columns = [(row["_key"], row[_HEADER_FIELD]) for row in ordered]
    if not columns:
        return [], []
    return columns, [(field, [row[field] for row in ordered]) for field in _ROW_FIELDS]


def _host_line(stats: BoxStats) -> str:
    """The figures, and the machine they are figures OF.

    cassini-ns3d: this printed cores/load/mem/psi for an unnamed box. A
    defaulted host and a deliberately requested one rendered identically, so an
    agent whose `REMOTE_TEST_HOST` never reached the process read a completely
    ordinary report about another machine — cassini-dche's false-evidence
    shape, on the one surface dche could not reach, because the phrase it needed
    lived in main.py and this module may not import that (a cycle).

    `runtime.host_phrase()` is that same phrase, now shared, so this line and
    `cassini status`/`run`/`logs` cannot describe the same box in two
    vocabularies. Leading, not trailing: which machine is the qualifier for
    every number after it.
    """
    h = stats.host
    psi = f"{h.psi_cpu:.1f}%" if h.psi_cpu is not None else "-"
    return (
        f"{runtime.host_phrase()}   "
        f"cores {h.cores}   load {h.load1:.2f} / {h.load5:.2f}   "
        f"mem {h.mem_used_gb:.1f} / {h.mem_total_gb:.1f} GB   psi(cpu) {psi}"
    )


def _disk_line(stats: BoxStats) -> str:
    if stats.disk is None:
        return "disk (/srv): not available"
    return f"disk (/srv)  {stats.disk.avail} free   {stats.disk.use_percent} used"


def _error_line(stats: BoxStats) -> Text:
    """A `Text`, not a str: a str handed to a widget is parsed as MARKUP, and
    the error is whatever the failing command said. Docker's ssh transport
    says `command [ssh -o ... dial-stdio] has exited`; that bracketed span
    failed to parse and the banner never appeared at all (cassini-nwan)."""
    return Text(f"⚠ could not reach the daemon: {stats.error}")


class StatsApp(App):
    """One screen: host facts, disk headroom, live runs, and Docker's own
    reclaim table.

    set_interval owns the refresh — no hand-computed sleep remainder, no
    manual screen/terminal lifecycle management. That is what this file
    exists to demonstrate over `top.py`'s hand-rolled Live loop.

    The runs table's DATA and cell decisions are top.py's own
    (run_rows()/top.snapshot(), imported, not re-implemented) — this class
    owns only the textual widget tree, the transposed layout (see the module
    docstring), and the refresh/toggle mechanics around it.
    """

    TITLE = "cassini stats"
    BINDINGS = [("q", "quit", "Quit"), ("a", "toggle_all", "All runs"), ("k", "kill_run", "Kill run")]

    CSS = """
    #host, #disk, #runs-label, #cache-label { height: auto; padding: 0 1; }
    DataTable { height: auto; }
    """

    def __init__(
        self,
        *,
        observer: daemon.Observer,
        mutator: daemon.Mutator,
        interval: float = 5.0,
        show_all: bool = False,
    ) -> None:
        super().__init__()
        # Handed in by whoever launched the app (cassini-ry7g.3): the poll
        # worker reads the box's cache through `observer`, and the 'k' key
        # kills through both. The app builds neither.
        self._observer = observer
        self._mutator = mutator
        self._interval = interval
        self._show_all = show_all
        # Set by every _render(); action_toggle_all re-renders from this
        # rather than triggering a fresh poll, so the key answers instantly
        # instead of waiting out the next refresh tick.
        self._last: BoxStats | None = None
        # The last poll _refresh() started. While it is still out, _refresh()
        # hands it back instead of starting another (cassini-zih9).
        self._poll: Worker[None] | None = None
        # The run the cursor was on when 'a' revealed the finished runs, so
        # hiding them again returns the cursor to it.
        self._before_reveal: str | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical():
            yield Static(id="host")
            yield Static(id="disk")
            yield Static("Runs", id="runs-label")
            yield DataTable(id="runs")
            yield Static("Build cache", id="cache-label")
            yield DataTable(id="cache")
        yield Footer()

    def on_mount(self) -> None:
        # No columns here: the runs table's columns are the runs themselves,
        # so _render() builds them.
        self.query_one("#runs", DataTable).cursor_type = "column"
        cache = self.query_one("#cache", DataTable)
        cache.add_columns("Kind", "Total", "Active", "Size", "Reclaimable")
        self._refresh()
        self.set_interval(self._interval, self._refresh)
        if not self.is_headless:
            # AFTER, not before, App.run() -- LinuxDriver's own
            # start_application_mode() (which runs before on_mount() ever
            # fires) unconditionally does signal.signal(SIGCONT,
            # self._sigcont_application) itself, so a handler installed any
            # earlier is simply overwritten the moment the app actually
            # starts. Registering here, once real application mode is
            # already active, is what makes this one win instead.
            # is_headless (not a bespoke flag) is what keeps
            # App.run_test()'s driver — which creates none of these
            # threads at all — from ever installing this.
            install_sigcont_watchdog()

    def _selected_key(self) -> str | None:
        """The poll key of the run whose column the cursor is on. None when the
        table has no run to be on."""
        runs_table = self.query_one("#runs", DataTable)
        try:
            cell = runs_table.coordinate_to_cell_key(runs_table.cursor_coordinate)
        except CellDoesNotExist:
            return None
        return cell.column_key.value

    def action_toggle_all(self) -> None:
        """Mirrors `cassini top --all` — but live, not launch-time only.

        top.py's own `--all` is a CLI flag with no interactive equivalent
        (cassini-zky): a run that finishes between polls just disappears
        from the default view, indistinguishable from nothing having
        happened. Re-rendering from `self._last` rather than re-polling
        means the toggle is instant and does not cost another ~2s round
        trip just to change how already-fetched data is displayed.
        """
        self._show_all = not self._show_all
        if self._last is None:
            return
        runs_table = self.query_one("#runs", DataTable)
        if self._show_all:
            # The revealed runs can all sit in columns past the right edge, so
            # the cursor goes to the first of them, which scrolls it into view
            # (cassini-r8zb, owner's decision); 'a' again puts it back.
            self._before_reveal = self._selected_key()
            shown = {column.key for column in runs_table.ordered_columns}
            self._render(self._last)
            revealed = [column.key for column in runs_table.ordered_columns if column.key not in shown]
            if revealed:
                runs_table.move_cursor(column=runs_table.get_column_index(revealed[0]))
            return
        self._render(self._last)
        back, self._before_reveal = self._before_reveal, None
        if back is not None:
            try:
                runs_table.move_cursor(column=runs_table.get_column_index(back))
            except ColumnDoesNotExist:
                pass  # the run the cursor was on finished while the others were shown

    def action_kill_run(self) -> None:
        """Kill the supervisor of the run the cursor is currently on
        (cassini-u39) — never "whatever this worktree currently has
        running": a worktree can carry several concurrent runs, and this
        must act on the exact one selected.

        The run is the one whose column is selected, looked up by the poll key
        that column carries — never by its position, which moves whenever a run that sorts earlier appears.

        Safe to read the cursor synchronously here, unlike a naive read
        inside _render(): _render()'s own cursor-preservation step (see its
        docstring) keeps the cursor pointing at whatever run the user last
        interacted with across every poll tick, rather than wherever
        DataTable.clear() happened to reset it to.
        """
        key = self._selected_key()
        run = self._last.runs.get(key) if self._last is not None and key is not None else None
        if run is None:
            self.notify("no run selected", severity="warning")
            return
        wid, run_id = run.wid, run.run_id
        if wid is None:
            # No container in this row carries a wid label at all -- not
            # merely "no run_id" (handled below, in _kill_and_notify); there
            # is nothing to target a kill at, wid-scoped or otherwise.
            self.notify("cannot kill: this row has no worktree identity", severity="warning")
            return
        self.run_worker(lambda: self._kill_and_notify(wid, run_id), thread=True, group="kill")

    def _kill_and_notify(self, wid: str, run_id: str | None) -> None:
        """Runs OFF the main thread (the kill is blocking subprocess/ssh I/O,
        same reasoning as _poll_and_render). A SEPARATE worker group ("kill",
        not "poll") from _refresh()'s own group: a kill in flight must not be
        silently cancelled by the next 5s poll tick's worker, nor vice versa --
        they are independent operations that both happen to touch the daemon.

        run_id=None (a run-id-less row, e.g. an idle worktree with only a
        warm sidecar) is passed through as-is, not refused: state._group()
        guarantees a worktree is never split across both a run-id'd key AND
        a bare-wid key at once, so a bare-wid row is never "one of several
        concurrent runs" -- a wid-scoped kill is unambiguous there, same as
        `cassini kill` has always done.

        What the kill did is `kill.kill_run`'s record, the one `cassini
        kill` prints (cassini-zz1l). This handler used to run its own copy of
        that procedure and write its own sentences, which drifted: it never
        said which stack it had spared, and it named the kind from the row
        rather than from what the kill found. It now chooses only the channel:
        one toast carrying every line of the verdict, a warning when any line
        is one. markup=False because the lines quote container ids and paths,
        and docker says its errors in square brackets (see _error_line()).

        No `force`: the TUI has no --force affordance, so a live sibling the
        kill was never meant to touch (cassini-gm1) is spared and named, and
        the verdict says how to override it from the command line.
        """
        try:
            # The widening announcement lands BEFORE its second round trip: in a
            # live TUI an unexplained pause between keypress and verdict is
            # indistinguishable from the app having hung.
            killed = kill_mod.kill_run(
                self._observer,
                self._mutator,
                wid,
                run_id=run_id,
                before_widening=lambda text: self.call_from_thread(self.notify, text, markup=False),
            )
        except Exception as exc:
            # markup=False: `exc` is whatever the failing command said, and
            # docker says it in square brackets — see _error_line().
            self.call_from_thread(self.notify, f"kill failed: {exc}", severity="error", markup=False)
            return
        verdict = killed.verdict
        self.call_from_thread(
            self.notify,
            "\n".join(text for _tone, text in verdict.lines),
            severity="warning" if verdict.warns else "information",
            markup=False,
        )
        # Blocks this thread until the poll after the kill has started. The
        # ignore is for textual's call_from_thread() annotation, which mypy
        # cannot solve for any coroutine function; the call itself awaits it.
        self.call_from_thread(self._poll_after_kill)  # type: ignore[arg-type]

    def _refresh(self) -> Worker[None]:
        """Off the event loop, not on it.

        box_stats() is ~2s of blocking subprocess I/O — three sequential
        SSH-touching calls, measured live. set_interval schedules its
        callback on the SAME asyncio loop textual uses for input handling
        and rendering: calling box_stats() directly here froze the WHOLE
        app for that entire window on every refresh, so a keypress landing
        mid-poll wasn't merely slow to redraw, it wasn't even READ until
        the blocking call returned — up to ~2s of "the app is ignoring me"
        for however long the poll happened to take. run_worker(thread=True)
        moves that blocking call to a background thread; call_from_thread
        in _poll_and_render is what hands the result back safely (textual
        widgets are not thread-safe to touch directly from a worker).

        One poll at a time, and none is cancelled (cassini-zih9). While a
        poll is still out, this returns that poll instead of starting
        another, so a tick that lands mid-poll is skipped: the poll still
        out will show what the tick would have, and the first tick after
        it lands polls again. That is what keeps `--interval 1` from
        starting SSH connections faster than they return.

        This used to start every poll with exclusive=True, which cancels
        the poll still out. A poll slower than the interval was then
        cancelled by every tick, so on a loaded box none ever finished for
        whoever awaited it: tests/test_stats_live.py failed with
        WorkerCancelled at a load average of 50-110. And cancelling a
        thread worker does not stop its thread. Textual only abandons the
        awaitable, so each cancelled poll still ran box_stats() to the end
        and still rendered: polls overlapped (five at once with a 0.7 s
        poll on a 0.2 s interval), and an older result could land over a
        newer one.

        Returns the Worker so a caller (a test) can `await worker.wait()`
        instead of guessing how long a real poll takes. It may be a poll
        that started before the call.
        """
        if self._poll is not None and not self._poll.is_finished:
            return self._poll
        self._poll = self.run_worker(self._poll_and_render, thread=True, group="poll")
        return self._poll

    async def _poll_after_kill(self) -> None:
        """A poll that starts after the kill, so the table shows what it did.

        A poll still out when the kill finished may have read the box
        before the kill, and `_refresh()` would hand that one back, so wait
        for it to land first. Only App shutdown cancels a poll now, so a
        cancelled one means there is nothing left to refresh.
        """
        in_flight = self._poll
        if in_flight is not None and not in_flight.is_finished:
            try:
                await in_flight.wait()
            except WorkerCancelled:
                return
        self._refresh()

    def _poll_and_render(self) -> None:
        """Runs OFF the main thread. box_stats() itself touches no textual
        state, so it needs nothing special here; call_from_thread is what
        makes the actual widget update in _render() safe."""
        stats = box_stats(self._observer)
        self.call_from_thread(self._render, stats)

    def _render(self, stats: BoxStats) -> None:
        """The half a test can drive directly, over a snapshot it built —
        `_refresh()` is the only part that touches the box, and a widget
        method cannot be called before `compose()` has run.

        On error, the cache AND runs tables go EMPTY rather than keeping
        the previous poll's rows on screen — a stale number with no visible
        age is a claim about right now, and this is not the file that
        should be guessing how stale is still honest to show.

        Saved to `self._last` unconditionally (including on error) so
        action_toggle_all always has the actual current snapshot to
        re-render from, rather than a render from before the box went
        unreachable.
        """
        self._last = stats
        if stats.error is not None:
            self.query_one("#host", Static).update(_error_line(stats))
            self.query_one("#disk", Static).update("")
        else:
            self.query_one("#host", Static).update(_host_line(stats))
            self.query_one("#disk", Static).update(_disk_line(stats))

        # run_rows() is top.py's OWN decision about which run wins a
        # worktree's slot and how each cell is styled (ORPHAN in red, an
        # UNHEALTHY-required service named, etc.) — cells are already Rich
        # Text objects, and DataTable renders those directly, so nothing
        # here re-derives what a cell should say. transpose() only turns
        # that list on its side.
        runs_table = self.query_one("#runs", DataTable)
        # Cursor preservation across THIS clear()/rebuild (cassini-u39):
        # DataTable.clear() unconditionally resets cursor_coordinate to
        # (0, 0), and this runs every poll tick (every 5s by default) — a
        # per-run action reading the cursor synchronously would silently
        # read whatever column clear() just landed it on, not what the user
        # actually selected. Save the selected run's own identity (its poll
        # key) before the clear, restore it after the rebuild if that run
        # is still present.
        selected_key = self._selected_key()
        runs_table.clear(columns=True)
        if stats.error is None:
            ordered, hidden = run_rows(stats.runs, show_all=self._show_all)
            columns, rows = transpose(ordered)
            for key, header in columns:
                # Text, not str: a str label is parsed as markup.
                runs_table.add_column(Text(header), key=key)
            for field, cells in rows:
                runs_table.add_row(*cells, key=field, label=Text(field))
            self.sub_title = f"+{hidden} older (a: all)" if hidden else ""
            if selected_key is not None:
                try:
                    runs_table.move_cursor(column=runs_table.get_column_index(selected_key))
                except ColumnDoesNotExist:
                    pass  # the previously-selected run finished/vanished this tick

        cache = self.query_one("#cache", DataTable)
        cache.clear()
        for cache_row in stats.cache:
            cache.add_row(cache_row.kind, cache_row.total, cache_row.active, cache_row.size, cache_row.reclaimable)


def install_sigcont_watchdog() -> None:
    """Mitigation only — the race lives in Textual's private Driver
    internals and no cassini-side code can prevent it (see this module's
    top-of-file comment for the mechanism). Detects the leak and
    self-restarts the process in place rather than leaving it silently
    deadlocked.

    Called from StatsApp.on_mount(), never from main() directly: Textual's
    own LinuxDriver.start_application_mode() unconditionally does
    signal.signal(SIGCONT, self._sigcont_application) as part of App.run()
    — a handler installed any earlier is simply overwritten the instant
    the app actually starts, and never fires at all. on_mount() runs after
    application mode is already active, which is what lets this one win.

    Relies on _original_termios already being set by main() — captured
    there specifically because it must happen BEFORE App.run() puts the
    tty into raw mode, which is strictly earlier than on_mount() ever
    gets to run.
    """
    if _original_termios is None:
        # Not a real tty (piped stdout, some CI/harness contexts) — no
        # driver thread pair can leak here and nothing to restore.
        return

    # Installing a handler here REPLACES whatever is currently in the
    # SIGCONT slot — Driver's own _sigcont_application, at this point in
    # the lifecycle. A signal slot holds exactly one handler; simply
    # overwriting it without calling through would silently break the
    # legitimate Ctrl-Z / App.suspend() resume path too (Driver would
    # never hear about the SIGCONT that's supposed to bring it back).
    # Saved so the normal-case branch below can still call it.
    _driver_sigcont_handler = signal.getsignal(signal.SIGCONT)

    def _on_sigcont(signum: int, frame: FrameType | None) -> None:
        # Call through FIRST, always: the duplication is a SIDE EFFECT of
        # Driver's own handler running (start_application_mode() creating a
        # new pair), not something detectable before it runs — a
        # legitimate Ctrl-Z / App.suspend() resume needs this call to
        # actually happen (App.suspend()'s own no_automatic_restart()
        # context is what keeps IT safe, not skipping the call), and a raw
        # SIGSTOP-triggered resume needs it to happen so the duplicate it
        # creates is even detectable afterward.
        if callable(_driver_sigcont_handler):
            _driver_sigcont_handler(signum, frame)

        names = [t.name for t in threading.enumerate()]
        if all(names.count(n) <= 1 for n in _DRIVER_THREAD_NAMES):
            return  # no duplication resulted — a normal resume, nothing to clean up

        # Best-effort: leave alt screen, show the cursor, disable mouse
        # tracking/bracketed paste, restore the pre-raw-mode termios
        # settings — via raw os.write() only, never the driver, Rich's
        # Console, or any buffered stdout/stderr object (a buffered
        # writer's own lock is exactly what the deadlock sits on). NOT
        # load-bearing for the actual recovery: os.execv() below starts a
        # brand-new process image, and that new image's own Driver sets
        # raw mode / alt screen unconditionally on its own startup
        # regardless of whatever state the tty is in beforehand — this is
        # only about not leaving a visibly broken screen in the moment
        # between "duplication detected" and "new image finishes its own
        # startup". Best-effort and swallowed on failure (observed live:
        # the driver's own resume, called just above, can leave sys.stdout
        # bound to an already-closed descriptor) rather than letting a
        # cosmetic failure here block the actual fix from running.
        try:
            fd = sys.stdout.fileno()
            os.write(fd, b"\x1b[?1000l\x1b[?1003l\x1b[?1006l\x1b[?2004l\x1b[?1049l\x1b[?25h")
            termios.tcsetattr(fd, termios.TCSADRAIN, _original_termios)
        except OSError:
            pass

        # os.execv, not os._exit: the leaked 'textual-input' thread is not
        # daemonic (unlike the writer thread), so a graceful exit is not
        # guaranteed to actually end the process. execv replaces the
        # process image outright, in the SAME pid — the old image,
        # threads included, simply ceases to exist; there is no supervisor
        # or relaunch loop to write, the process restarts itself in place.
        #
        # sys.orig_argv, not sys.argv: main.py's own `stats` command
        # rewrites sys.argv to ["cassini stats", *ctx.args] before calling
        # into this module (so stats_app.main()'s own argparse sees a
        # sensible prog name) — by the time this handler runs, sys.argv[0]
        # is that synthetic string, not a real executable path. orig_argv
        # is Python's own untouched record of the actual invocation
        # (guaranteed since 3.11, this project's floor).
        os.execv(sys.executable, sys.orig_argv)

    signal.signal(signal.SIGCONT, _on_sigcont)


def main(observer: daemon.Observer, mutator: daemon.Mutator) -> None:
    """`cassini stats`, run with the capabilities its launcher built once for
    this invocation (cassini-ry7g.3): `cassini stats`/`cassini top` hand theirs
    in, and this module's own `__main__` builds its own as an entry point."""
    ap = argparse.ArgumentParser(
        prog="cassini stats", description="Box health and live runs: load, memory, disk, build cache."
    )
    ap.add_argument("--once", action="store_true", help="print one snapshot as JSON and exit")
    ap.add_argument("--interval", type=float, default=5.0, help="refresh period in seconds (default 5)")
    ap.add_argument(
        "--all",
        action="store_true",
        help="every run, including finished ones (default: current run per worktree; 'a' toggles live)",
    )
    args = ap.parse_args()

    # cassini-2kn / cassini-10d: an agent-harness invocation has no real tty,
    # not even a piped-vs-terminal ambiguity to guess at -- App.run() launched
    # anyway, wrote raw ANSI into captured stdout, and read as "the box is
    # down" (exit 144) when it happened to fail, or as a permanent hang when
    # it happened to "succeed": set_interval keeps polling every --interval
    # seconds forever, because nothing can ever deliver the 'q' keypress that
    # would stop it -- there is no real input stream for a keypress to arrive
    # on. Confirmed live: a detached instance ran 15h15m at 100% CPU, and
    # TaskStop on a backgrounded call left the process alive underneath it.
    # Both stdout and stdin: a real terminal needs both to be interactive at
    # all, and this module's own tty-restore logic already treats a missing
    # stdout tty as "not a real tty" (see _original_termios's capture below).
    if args.once or not (sys.stdout.isatty() and sys.stdin.isatty()):
        print(as_json(box_stats(observer)))
        return

    capture_terminal()

    StatsApp(observer=observer, mutator=mutator, interval=args.interval, show_all=args.all).run()


if __name__ == "__main__":
    main(daemon.observer(), daemon.mutator())  # noqa: TID251
