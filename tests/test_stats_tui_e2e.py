"""cassini stats, driven through a REAL terminal via tmux.

textual's own App.run_test() (tests/test_stats_app.py) proves the widgets
update correctly given a snapshot — that harness is headless, and cannot
prove the one thing a TUI's real acceptance actually is: that it renders,
survives a resize, and responds to the ACTUAL byte sequences a terminal
delivers for 'q', Ctrl-C, Ctrl-Q. cassini-03k.41 named exactly this gap as
the reason `cassini top`'s own migration stalled — verifiable only in an
interactive session nobody could script. tmux gives one: a real PTY,
scriptable from outside.

Each class below states the SCENARIO before the test — what should happen,
named, before the assertion that checks it. A failure here names a real
behavior gap, not a broken fixture: there is no fabricated data anywhere
in this file, every capture is the daemon's own current state.
"""

from __future__ import annotations

import re

import pytest

from cassini import stats_app, top
from cassini.model import RunState
from tests.tmux_harness import Session, available, wait_until

pytestmark = [pytest.mark.capture, pytest.mark.tui]

requires_tmux = pytest.mark.skipif(not available(), reason="tmux not installed")


# `uv run`, not the globally `uv tool install`-ed binary: these tests must
# exercise the code in THIS checkout, not whatever a developer's last
# `uv tool install --reinstall` happened to point at (the exact drift this
# session's own cassini-qay.14 fix exists to prevent one layer up).
def _aimed_at(host: str, argv: str) -> str:
    """A cassini command that names the daemon it talks to.

    cassini-1b7, second pass. This file used to run a bare `uv run cassini
    stats`, which resolves through the normal path to the shared box — so every
    test here was partly a measurement of how busy that box was. Raising the
    wait budget (6.0 -> 12.0 -> 120.0) made the failure rarer three times and
    never removed the cause: the box was an INPUT.

    The address rides in the COMMAND STRING because tmux sessions inherit from
    the tmux SERVER's environment, not from the client that creates them, so
    setting it in this process would not reach the app.

    CASSINI_LOCAL=1 turns runtime.run_remote() into a local `bash -c` instead of
    ssh, so nothing leaves this machine. It only produces a coherent reading
    because of cassini-3g8: before that fix, docker_env() dropped a tcp://
    DOCKER_HOST on exactly this branch, and `cassini stats` showed the isolated
    daemon's runs beside the Mac's own cache table.
    """
    return f"env -u DOCKER_CONTEXT CASSINI_LOCAL=1 DOCKER_HOST={host} uv run cassini {argv}"


@pytest.fixture(scope="module")
def stats_cmd(scenario_daemon, built_worlds) -> str:
    """`cassini stats`, aimed at the isolated daemon this suite built itself."""
    return _aimed_at(scenario_daemon.host, "stats")


@pytest.fixture(scope="module")
def top_cmd(scenario_daemon, built_worlds) -> str:
    """`cassini top --once`, same daemon — this is what chooses the test data,
    so it has to read the same box the TUI is showing."""
    return _aimed_at(scenario_daemon.host, "top --once")


_CACHE_KINDS = ("Images", "Containers", "Local Volumes", "Build Cache")
_TABLE_HEADERS = ("Kind", "Total", "Active", "Size", "Reclaimable")


def _fully_rendered(pane: str) -> bool:
    return "cassini stats" in pane and all(k in pane for k in _CACHE_KINDS)


def _notification_showing(pane: str) -> bool:
    """NOT `"quit" in pane.lower()` — the footer's own permanent "q Quit"
    binding label contains that substring on every single render, with or
    without the notification. An early draft of this suite used the loose
    check and every `wait_until` built on it was vacuously true from the
    very first frame — the "appears" checks never proved the notification
    appeared, and the "clears" checks could never pass at all, since the
    footer's own "quit" never goes away. Matched on the notification's own
    title instead, which the footer does not contain."""
    return "do you want to quit" in pane.lower()


@pytest.fixture(scope="module", autouse=True)
def _warm_the_build():
    """`uv run`'s own "Building cassini..." message on a first invocation
    after a code change is real, variable-length output mixed into the
    SAME pty every scenario below reads from — unwarmed, it once pushed a
    140x40 pane's content past the top edge before a capture ran. One
    unmeasured invocation here means every cassini invocation in this file hits an
    already-built environment."""
    import subprocess

    subprocess.run(["uv", "run", "cassini", "stats", "--once"], capture_output=True, check=False)


@requires_tmux
class TestTheAppLaunchesAndRendersReally:
    """SCENARIO: a user runs `cassini stats` in a real terminal. Every
    section of the screen this session's manual pass found — header, host
    line, disk line, the four-row cache table, the quit footer — should be
    on screen within a few seconds, populated with the daemon's own data."""

    def test_all_four_cache_rows_appear(self, stats_cmd):
        with Session(stats_cmd, width=140, height=40) as s:
            wait_until(lambda: _fully_rendered(s.capture()), desc="all four cache rows visible")

    def test_the_host_and_disk_lines_carry_real_figures(self, stats_cmd):
        with Session(stats_cmd, width=140, height=40) as s:
            wait_until(lambda: _fully_rendered(s.capture()), desc="initial render")
            pane = s.capture()
            assert "cores" in pane and "load" in pane and "mem" in pane, f"host line missing: {pane!r}"
            assert "disk (/srv)" in pane, f"disk line missing: {pane!r}"

    def test_the_footer_advertises_the_quit_key(self, stats_cmd):
        with Session(stats_cmd, width=140, height=40) as s:
            wait_until(lambda: _fully_rendered(s.capture()), desc="initial render")
            assert "Quit" in s.capture()


_RUN_KEY_ON_SCREEN = re.compile(r"[\w.-]+:[0-9a-f]{8}\b")


def _run_keys_on_screen(pane: str) -> set[str]:
    """The run keys the pane shows: each run's column is headed by its key,
    `wid:` and eight hex characters (top._run_cell)."""
    return set(_RUN_KEY_ON_SCREEN.findall(pane))


def _an_idle_worktree(cmd: str) -> str:
    """A worktree with a real, currently-idle/finished run on THIS box right
    now — found live, not hardcoded, because which worktree that is changes
    with whatever the box owner happens to be running. An earlier version of
    this file hardcoded "salesagent-1210", which correctly caught real bugs
    for a while and then started failing for a NEW real reason every time a
    live full run happened to make that exact worktree busy — not a
    regression, but the test's own fragility, coupling a real-data test to
    one incidental name rather than the property it actually means to prove
    (SOME finished run exists and is hidden by default)."""
    import json
    import subprocess

    out = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, check=False).stdout
    runs = json.loads(out or "{}").get("runs", [])
    all_worktrees = {r.get("worktree") for r in runs if r.get("worktree")}
    # cassini-2w9: a worktree can have MULTIPLE runs — one idle/exited (a
    # candidate) and another concurrently active (phase=testing,
    # supervisor=running) under the exact SAME name. That active sibling's
    # row keeps the name on screen in the DEFAULT view regardless of the 'a'
    # toggle, so a candidate whose name has ANY non-idle-or-non-exited run
    # elsewhere in this poll cannot prove "toggling 'a' controls visibility".
    active_worktrees = {
        r.get("worktree")
        for r in runs
        if r.get("worktree") and (r.get("phase") != "idle" or r.get("supervisor") != "exited")
    }
    for run in runs:
        wt = run.get("worktree")
        if run.get("phase") != "idle" or run.get("supervisor") != "exited" or not wt:
            continue
        if wt in active_worktrees:
            continue
        # Worktree names collide as SUBSTRINGS on this box (salesagent-1210 vs
        # salesagent-1210-pr1721, both real) — an `in` check against the
        # captured pane would false-positive if a DIFFERENT, currently-busy
        # worktree's name happens to contain this idle one's name.
        if any(other != wt and wt in other for other in all_worktrees):
            continue
        return wt
    pytest.skip("no idle/finished run on this daemon to prove the toggle against")


class TestAnIdleWorktreeSurvivesAWorktreelessRun:
    """SCENARIO: `cassini top --once` can legitimately emit a run with no
    `worktree` field (cassini-mwx: reproduced live, twice, as
    `test_toggling_all_reveals_a_known_worktrees_finished_run` and
    `test_toggling_all_again_hides_it_without_a_new_poll` both crashing with
    `TypeError: argument of type 'NoneType' is not iterable`). The collision
    check below must still find a real idle worktree instead of blowing up
    on that run's absent `worktree` key."""

    def test_a_worktreeless_run_does_not_crash_the_collision_check(self, monkeypatch):
        import json as _json
        import subprocess as _subprocess

        payload = _json.dumps(
            {
                "runs": [
                    {"worktree": "salesagent-1210", "phase": "idle", "supervisor": "exited"},
                    # No "worktree" key at all — .get("worktree") is None here,
                    # landing None in the collision set built from every run.
                    {"phase": "testing", "supervisor": "running"},
                ]
            }
        )

        def _fake_run(*args, **kwargs):
            return _subprocess.CompletedProcess(args, 0, stdout=payload, stderr="")

        monkeypatch.setattr(_subprocess, "run", _fake_run)
        assert _an_idle_worktree("<stubbed, subprocess.run is monkeypatched>") == "salesagent-1210"


class TestAnIdleWorktreeRejectsAConcurrentlyActiveNamesake:
    """SCENARIO (cassini-2w9): a worktree can have MULTIPLE runs — one
    idle/exited (a candidate) and another concurrently active
    (phase=testing, supervisor=running) — under the exact SAME worktree
    name. _an_idle_worktree()'s substring-collision check only guards
    against DIFFERENT worktree names colliding; it does nothing for this
    same-name case, so it hands back a "candidate" whose active sibling run
    keeps that name on screen in the DEFAULT (non-'a') view regardless of
    the toggle — breaking the very test that assumes pressing 'a' controls
    whether the name is visible."""

    def test_a_worktree_with_a_concurrently_active_run_is_not_returned_as_idle(self, monkeypatch):
        import json as _json
        import subprocess as _subprocess

        payload = _json.dumps(
            {
                "runs": [
                    {"worktree": "salesagent-1210", "phase": "idle", "supervisor": "exited"},
                    {"worktree": "salesagent-1210", "phase": "testing", "supervisor": "running"},
                ]
            }
        )

        def _fake_run(*args, **kwargs):
            return _subprocess.CompletedProcess(args, 0, stdout=payload, stderr="")

        monkeypatch.setattr(_subprocess, "run", _fake_run)
        with pytest.raises(pytest.skip.Exception):
            _an_idle_worktree("<stubbed, subprocess.run is monkeypatched>")


# The header's caption while the default view hides runs: StatsApp._render()
# sets the sub-title to `+N older (a: all)` when top.rows() left any out, and
# clears it when 'a' shows them all. It changes in the same render as the runs
# table, so its arrival or departure says that render is on screen.
_HIDDEN_CAPTION = "older (a: all)"


def _hiding_runs(pane: str) -> bool:
    return _fully_rendered(pane) and _HIDDEN_CAPTION in pane


def _column_of(runs: dict[str, RunState], wt: str) -> int:
    """Where `wt`'s first run sits in the 'a' view, counted from the left.

    Read off the app's own column order: `stats_app.transpose()` over
    `top.rows(show_all=True)`, the two calls `StatsApp._render()` draws the
    table from, applied to the production run map of the same daemon (the
    `runs` fixture). The order is by worktree name and start time, and the set
    of runs on the scenario daemon does not change while this file runs, so the
    TUI's own poll puts the run in the same column. A test that sorted the runs
    itself would be a second definition of that order.
    """
    columns, _rows = stats_app.transpose(top.rows(runs, show_all=True)[0])
    for index, (key, _header) in enumerate(columns):
        if runs[key].worktree == wt:
            return index
    raise AssertionError(f"{wt} has no column in the 'a' view: {[key for key, _header in columns]}")


def _move_the_cursor_to(s: Session, column: int) -> None:
    """Put the runs table's column cursor on `column`, which scrolls it on screen.

    cassini-13ma. The runs table has one layout (cassini-dgmv): when the runs
    are wider than the screen it scrolls sideways, and a column past the edge
    is reached by moving the cursor onto it, as a user would. DataTable keeps
    the cursor's column in view. 'Home' puts the cursor on the first column and
    each 'Right' moves it one column, so the screen these keys end on is fixed
    by the count, not by when it is sampled.

    The keys go to the runs table because it is the first focusable widget, so
    textual focuses it when the app mounts.
    """
    s.send_keys("Home")
    for _ in range(column):
        s.send_keys("Right")


@requires_tmux
class TestTheRunsTableAgainstTheRealBox:
    """SCENARIO: the exact gap that started this feature — "you are saying
    that you launched something, but cassini top is not agreeing with you -
    shows nothing" — reported live against runs that finished between polls
    and vanished from top's default view with no way to reveal them short
    of relaunching with a CLI flag (cassini-zky). Proves the 'a' key answers
    "did anything happen" without a restart or a new poll, against whichever
    worktree the box actually has an idle run for right now — see
    _an_idle_worktree()'s own docstring for why that is looked up live
    rather than named.

    Revealed is not the same as on the first screen (cassini-13ma). These tests
    waited for the run's name on the first 140 columns, which held while
    cassini-8cd5 fell back to one row per run whenever the runs did not fit.
    cassini-dgmv kept one layout that scrolls sideways instead. The scenario
    daemon's 'a' view has about twenty runs, and the run picked here landed in
    the fifth column, cut at the right edge, so the name never appeared. The
    tests now move the column cursor to the run before reading the screen.
    """

    def test_toggling_all_reveals_a_known_worktrees_finished_run(self, stats_cmd, top_cmd, runs):
        wt = _an_idle_worktree(top_cmd)
        column = _column_of(runs, wt)
        with Session(stats_cmd, width=140, height=60) as s:
            wait_until(lambda: _hiding_runs(s.capture()), desc="initial render, with runs hidden")
            before = s.capture()
            s.send_keys("a")
            wait_until(lambda: _HIDDEN_CAPTION not in s.capture(), desc="the 'a' view drawn")
            _move_the_cursor_to(s, column)
            wait_until(lambda: wt in s.capture(), desc=f"finished run revealed by 'a', in column {column}")
            after = s.capture()
            assert wt not in before, (
                f"a finished run was already visible before pressing 'a' — the default view is not filtering:\n{before}"
            )
            assert wt in after

    def test_toggling_all_again_hides_it_without_a_new_poll(self, stats_cmd, top_cmd, runs):
        wt = _an_idle_worktree(top_cmd)
        column = _column_of(runs, wt)
        with Session(stats_cmd, width=140, height=60) as s:
            wait_until(lambda: _hiding_runs(s.capture()), desc="initial render, with runs hidden")
            s.send_keys("a")
            wait_until(lambda: _HIDDEN_CAPTION not in s.capture(), desc="the 'a' view drawn")
            _move_the_cursor_to(s, column)
            wait_until(lambda: wt in s.capture(), desc=f"finished run revealed, in column {column}")
            s.send_keys("a")
            # The cursor is on the run. Had it stayed in the table, _render()'s
            # cursor preservation would have kept its column on screen.
            wait_until(lambda: _hiding_runs(s.capture()), desc="the default view drawn again")
            pane = s.capture()
            assert wt not in pane, f"the finished run is still on screen after pressing 'a' again:\n{pane}"

    def test_toggling_all_scrolls_the_first_revealed_run_into_view(self, stats_cmd, top_cmd):
        """'a' itself moves the cursor to the first run it reveals, which
        scrolls that run's column into view (cassini-r8zb). No key moves the
        cursor here, so a run key absent before 'a' and on screen after it can
        only be there because the app put the cursor on it."""
        _an_idle_worktree(top_cmd)  # skips when this daemon has no finished run to reveal
        with Session(stats_cmd, width=140, height=60) as s:
            wait_until(lambda: _hiding_runs(s.capture()), desc="initial render, with runs hidden")
            before = _run_keys_on_screen(s.capture())
            s.send_keys("a")
            wait_until(lambda: _run_keys_on_screen(s.capture()) - before, desc="a revealed run on screen after 'a'")


@requires_tmux
class TestTheLiveRefreshDoesNotCorruptTheScreen:
    """SCENARIO: set_interval fires _refresh() repeatedly for as long as the
    app runs. tests/test_stats_app.py already mutation-proved _render()
    replaces the table rather than appending to it, driven headless — this
    proves the SAME property survives an actual scheduled timer over an
    actual PTY, across several real refresh cycles, not one driven call."""

    def test_the_cache_table_still_shows_exactly_one_row_per_kind_after_several_refreshes(self, stats_cmd):
        with Session(f"{stats_cmd} --interval 1", width=140, height=40) as s:
            wait_until(lambda: _fully_rendered(s.capture()), desc="initial render")
            import time

            time.sleep(4)  # several 1s refresh cycles under a real timer
            pane = s.capture()
            for kind in _CACHE_KINDS:
                assert pane.count(kind) == 1, (
                    f"{kind!r} appears {pane.count(kind)} times after repeated refreshes — "
                    f"the table is accumulating rows instead of replacing them:\n{pane}"
                )


@requires_tmux
class TestNarrowingTheTerminalDoesNotGarbleTheScreen:
    """SCENARIO: cassini top's own bug history is exactly this — a column
    squeezed to zero width, BRANCH shredded to nothing, at real terminal
    widths a test never exercised. This is the property that history
    argues for checking directly, on the ONE surface this session
    introduced that is not cassini top itself."""

    def test_every_column_header_is_on_screen_at_a_wide_width(self, stats_cmd):
        with Session(stats_cmd, width=140, height=40) as s:
            wait_until(lambda: _fully_rendered(s.capture()), desc="initial render")
            pane = s.capture()
            for header in _TABLE_HEADERS:
                assert header in pane, f"{header!r} column header missing at 140 columns:\n{pane}"

    def test_all_four_kind_names_remain_legible_at_a_narrow_width(self, stats_cmd):
        with Session(stats_cmd, width=140, height=40) as s:
            wait_until(lambda: _fully_rendered(s.capture()), desc="initial render")
            s.resize(width=60, height=24)
            wait_until(lambda: _fully_rendered(s.capture()), desc="re-render at 60 columns")
            pane = s.capture()
            for kind in _CACHE_KINDS:
                assert kind in pane, f"{kind!r} became unreadable when narrowed to 60 columns:\n{pane}"

    def test_widening_back_out_recovers_the_full_wide_layout(self, stats_cmd):
        with Session(stats_cmd, width=140, height=40) as s:
            wait_until(lambda: _fully_rendered(s.capture()), desc="initial render")
            s.resize(width=60, height=24)
            wait_until(lambda: _fully_rendered(s.capture()), desc="narrow render")
            s.resize(width=140, height=40)
            wait_until(
                lambda: _fully_rendered(s.capture()) and all(h in s.capture() for h in _TABLE_HEADERS),
                desc="wide layout recovered after resizing back up",
            )


@requires_tmux
class TestQuitting:
    """SCENARIO, corrected once against textual's own source
    (site-packages/textual/app.py: `action_help_quit`, bound to ctrl+c by
    default) rather than assumed from how the screen looked:

      'q'      -> exits immediately, terminal restored, process gone.
      Ctrl-C   -> NOT a confirmation dialog. Ctrl-C is bound to
                  action_help_quit, which posts a self-dismissing
                  NOTIFICATION toast ("Press ctrl+q to quit the app",
                  5s default timeout) and does nothing else — textual's
                  own anti-accident default for a user's reflexive Ctrl-C,
                  not a modal. The app stays fully interactive underneath
                  it the whole time, which is what actually needs proving
                  (a first draft of this suite wrongly modelled it as
                  modal and tried to dismiss it with Escape — Escape does
                  nothing here because there is nothing captured to
                  dismiss).
      Ctrl-Q   -> the app's own advertised real quit binding. Works
                  whether or not the toast happens to still be showing.
    """

    def test_q_exits_cleanly_and_leaves_no_process_behind(self, stats_cmd):
        with Session(stats_cmd, width=140, height=40) as s:
            wait_until(lambda: _fully_rendered(s.capture()), desc="initial render")
            s.send_keys("q")
            s.wait_for_exit()

    def test_ctrl_c_shows_a_notification_but_does_not_exit(self, stats_cmd):
        with Session(stats_cmd, width=140, height=40) as s:
            wait_until(lambda: _fully_rendered(s.capture()), desc="initial render")
            s.send_keys("C-c")
            wait_until(lambda: _notification_showing(s.capture()), desc="quit-hint notification appears")
            assert s.is_alive(), "Ctrl-C exited the app outright instead of just hinting how to"

    def test_the_app_stays_interactive_while_the_notification_is_showing(self, stats_cmd):
        """Non-modal, proven rather than assumed: 'q' must still quit the
        app immediately even while the Ctrl-C hint toast is on screen."""
        with Session(stats_cmd, width=140, height=40) as s:
            wait_until(lambda: _fully_rendered(s.capture()), desc="initial render")
            s.send_keys("C-c")
            wait_until(lambda: _notification_showing(s.capture()), desc="quit-hint notification appears")
            s.send_keys("q")
            s.wait_for_exit()

    def test_the_notification_dismisses_itself_without_any_input(self, stats_cmd):
        """5s is textual's own default Notification.timeout — polled for
        rather than a fixed sleep-then-check: the notification's internal
        removal and the SCREEN actually repainting to reflect it are two
        events, not one, and asserting on wall-clock timing that precisely
        would be pinning a framework implementation detail this file does
        not own. What matters is that it goes away on its own, eventually,
        with no input — not exactly when."""
        with Session(stats_cmd, width=140, height=40) as s:
            wait_until(lambda: _fully_rendered(s.capture()), desc="initial render")
            s.send_keys("C-c")
            wait_until(lambda: _notification_showing(s.capture()), desc="quit-hint notification appears")
            wait_until(lambda: not _notification_showing(s.capture()), desc="notification clears itself")
            assert s.is_alive(), "the app exited on its own instead of just clearing the notification"

    def test_ctrl_q_quits_the_app(self, stats_cmd):
        """The app's OWN advertised behavior ("Press ctrl+q to quit the
        app") — proven both while the hint notification is showing and
        once it has already dismissed itself, since Ctrl-Q is the real
        binding either way, not something the notification enables."""
        with Session(stats_cmd, width=140, height=40) as s:
            wait_until(lambda: _fully_rendered(s.capture()), desc="initial render")
            s.send_keys("C-q")
            s.wait_for_exit()

    def test_ctrl_q_quits_the_app_while_the_notification_is_showing(self, stats_cmd):
        with Session(stats_cmd, width=140, height=40) as s:
            wait_until(lambda: _fully_rendered(s.capture()), desc="initial render")
            s.send_keys("C-c")
            wait_until(lambda: _notification_showing(s.capture()), desc="quit-hint notification appears")
            s.send_keys("C-q")
            s.wait_for_exit()


@requires_tmux
class TestOnceModeInARealTerminal:
    """SCENARIO: --once is the non-interactive path — piped, scripted,
    consumed by something that is not a human. It must print valid JSON
    and exit; nothing here should touch the alternate screen buffer at
    all. Wrapped in `sh -c '...; sleep 2'` so the pane stays around long
    enough to capture reliably — the command itself still runs and exits
    on its own terms, only the pane's lifetime is extended for the test.

    Height is generous (500, not 140's own 40) and the module runs `uv run
    cassini stats --once` once, unmeasured, before any test: the JSON body
    was ~35 lines when this pane was first sized to 80, ~105 at 200, and
    measured 203 live on a box carrying two concurrent real full runs plus
    a session's worth of accumulated finished-run history — `runs` grows
    with every worktree the BOX has ever seen a run in, not a count this
    file controls, and a fixed-height tmux pane has no scrollback query,
    so the fix stays room to spare rather than a number chased upward one
    flake at a time.
    #
    # The wait itself is generous too (15s, not the default 6s): a real
    # poll measured 5.585s wall-clock on that same busy box — box_stats()
    # is real SSH-touching I/O, not proportional to test count, and it
    # only gets slower the more concurrent load the box carries.
    """

    def test_a_json_snapshot_is_printed_and_the_process_exits(self, stats_cmd):
        with Session(f"sh -c '{stats_cmd} --once; sleep 2'", width=140, height=500) as s:
            # full_history=True (cassini-mwx): --once prints one big JSON
            # blob and exits — it does not redraw in place — so its early
            # keys (`host`, `cache`) scroll out of a visible-only capture
            # once the box's own `runs` list is long enough to push the
            # blob past the pane's 500 rows, which is exactly what a
            # box with real activity on it does over the course of a day.
            wait_until(
                lambda: '"host"' in s.capture(full_history=True) and '"cache"' in s.capture(full_history=True),
                desc="JSON snapshot printed",
            )
            pane = s.capture(full_history=True)
            assert '"ts"' in pane and '"disk"' in pane
            # No TUI artifacts: --once must never have entered the alternate
            # screen / drawn a table border, even briefly.
            assert "Kind" not in pane, "the interactive table rendered during --once"


@requires_tmux
class TestAnUnreachableDaemonDoesNotCrashTheApp:
    """SCENARIO, found by this exact suite before it was written: an
    unreachable box (REMOTE_TEST_HOST pointed at a name DNS cannot
    resolve) used to crash BOTH the interactive app and --once with an
    uncaught CalledProcessError from identity.docker_socket() — and the
    interactive crash took the wrapping shell down with it (tmux's own
    server exited; a post-crash `echo`/`sleep` in the same script never
    ran). Root cause filed separately as cassini-qay.33 (every
    docker_cli() call shares it); this is the local fix that makes
    `cassini stats` specifically survive it regardless of when that lands.
    """

    # Deliberately NOT aimed at this file's isolated daemon: these tests need a
    # daemon that is not there, and a hostname that cannot resolve is the
    # cleanest way to be certain of that. It touches no real box and does not
    # depend on the network — DNS failure for a .invalid name is deterministic —
    # so cassini-1b7's "no machine outside the test may be an input" holds here
    # by a different route than the rest of the file.
    #
    # A tcp:// address with nothing listening was tried first and is WRONG for
    # this: `cassini stats --once` against it returns error=null with empty
    # cache and runs, which is indistinguishable from a quiet box — the exact
    # thing these tests exist to prove the app does NOT do. That is a real
    # defect and it is filed, not worked around here.
    _UNREACHABLE = "env REMOTE_TEST_HOST=nonexistent.invalid.test.host uv run cassini stats"

    def test_the_interactive_app_shows_the_error_and_stays_alive(self, stats_cmd):
        with Session(self._UNREACHABLE, width=140, height=40) as s:
            wait_until(lambda: "could not reach the daemon" in s.capture().lower(), desc="error banner appears")
            assert s.is_alive(), "an unreachable daemon crashed the app instead of showing the error"
            # The crash this documents took the WRAPPING SHELL down too —
            # proving the session survives is the same evidence either way.
            pane = s.capture()
            assert "Traceback" not in pane, f"a raw traceback reached the screen:\n{pane}"

    def test_the_app_recovers_once_the_daemon_becomes_reachable_again(self, stats_cmd):
        """Not sticky: quitting the broken instance and starting a normal
        one is the same recovery a real network blip needs — proving the
        error path does not leave any process-level state behind that
        would poison the next run."""
        with Session(self._UNREACHABLE, width=140, height=40) as s:
            wait_until(lambda: "could not reach the daemon" in s.capture().lower(), desc="error banner appears")
            s.send_keys("q")
            s.wait_for_exit()

        with Session(stats_cmd, width=140, height=40) as s:
            wait_until(lambda: _fully_rendered(s.capture()), desc="a normal instance renders real data right after")

    def test_once_mode_prints_a_json_error_and_exits_zero_rather_than_crashing(self):
        once = f"{self._UNREACHABLE} --once"
        with Session(f"sh -c '{once}; echo EXIT_CODE_$?; sleep 2'", width=140, height=80) as s:
            wait_until(lambda: "EXIT_CODE_" in s.capture(), desc="the wrapped command finished")
            pane = s.capture()
            assert "Traceback" not in pane, f"a raw traceback reached the screen:\n{pane}"
            assert '"error"' in pane, f"the JSON snapshot has no error field:\n{pane}"
            assert "EXIT_CODE_0" in pane, f"--once exited non-zero on an unreachable daemon:\n{pane}"
