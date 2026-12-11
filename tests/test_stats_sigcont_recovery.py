"""cassini-2ap regression: a raw SIGSTOP/SIGCONT cycle on `cassini stats`
must not leak a duplicate Textual driver output/input thread pair.

CONFIRMED root cause (cassini-2ap's own diagnosis, live-reproduced against
this exact pid-finding/thread-counting recipe on 2026-08-16): textual==8.2.8's
LinuxDriver.start_application_mode() unconditionally spins up a brand-new
'textual-output' WriterThread and 'textual-input' Thread on every SIGCONT,
with no check for a still-alive pair from before the stop -- because SIGSTOP
cannot be caught by anything (not by cassini, not by Textual), it bypasses
Textual's own, correctly-paired SIGTSTP teardown (_sigtstp_application)
entirely. This is why the reproduction below sends a raw `kill -STOP`/
`kill -CONT`, never Ctrl-Z: Ctrl-Z delivers SIGTSTP, a different signal that
Textual already handles correctly, and would not reproduce this bug at all.

Live-measured baseline: a freshly-rendered `cassini stats` process has 4
threads (`ps -M -p <pid>`, header line excluded). ONE raw STOP/CONT cycle
leaks it to 6 (+1 'textual-output', +1 'textual-input'), and -- this is the
part that makes it a genuine leak rather than a slow recovery -- the count
never comes back down on its own; it was still 6, unchanged, after waiting
six seconds past a full `--interval 1` poll cycle with no further signal.

cassini-2ap's refined design (see its DESIGN field) fixes this with a
signal.signal(SIGCONT, ...) handler installed at CLI entry (stats_app.py's
main(), not inside StatsApp itself) that, on detecting the duplicate pair via
threading.enumerate(), restores the terminal via raw os.write()/termios calls
and then os.execv()s the same argv back into the same pid -- so a fixed
process shows: identical pid across the cycle (execv replaces the image in
place, it does not relaunch under a new pid), thread count back at baseline
(a fresh process image has a fresh, non-duplicated thread set), and the
screen rendering normally again afterward.

NONE of that exists yet in stats_app.py (grep confirms zero references to
`signal`, `SIGCONT`, `execv`, or `threading` in that module as of this
writing) -- this test pins the behavior above and is expected to fail
exactly the way the live bug reproduces: thread count leaks from 4 to 6 and
never recovers within the wait window.
"""

from __future__ import annotations

import subprocess
import time

import pytest

from tests.tmux_harness import Session, available, wait_until

pytestmark = [pytest.mark.capture, pytest.mark.tui]

requires_tmux = pytest.mark.skipif(not available(), reason="tmux not installed")


# `uv run`, not the globally `uv tool install`-ed binary -- same rationale as
# tests/test_stats_tui_e2e.py's own CMD: this must exercise the code in THIS
# checkout. Plain, default interval (NOT --interval 1): the leak is purely a
# function of the SIGCONT/driver mechanism, independent of poll cadence, and
# a fast interval was measured live to add its own transient +1/+2 noise to
# the thread count (a "poll" group worker thread alive at the exact instant
# of measurement) -- the default keeps the baseline reading stable (4,
# sampled five times a second apart, live-verified) so the assertions below
# are pinned on the leak itself, not on incidental poll-thread churn.
@pytest.fixture(scope="module")
def stats_cmd(scenario_daemon, built_worlds) -> str:
    """`cassini stats`, aimed at the isolated daemon this suite built itself.

    cassini-1b7, second pass — see tests/test_stats_tui_e2e.py::_aimed_at for
    why the address rides in the command string rather than the environment,
    and why CASSINI_LOCAL=1 is what keeps this off the network.

    It matters more here than anywhere else in the suite: this test STOPs and
    CONTs a real process and then asks whether its thread count came back. A
    poll that is slow because a shared box is busy is indistinguishable, from
    inside that assertion, from a recovery that did not happen.
    """
    return f"env -u DOCKER_CONTEXT CASSINI_LOCAL=1 DOCKER_HOST={scenario_daemon.host} uv run cassini stats"


_CACHE_KINDS = ("Images", "Containers", "Local Volumes", "Build Cache")


def _fully_rendered(pane: str) -> bool:
    """Mirrors tests/test_stats_tui_e2e.py's own helper of the same name --
    duplicated rather than imported so this file stays runnable on its own
    and does not couple two independent regression suites together."""
    return "cassini stats" in pane and all(k in pane for k in _CACHE_KINDS)


def _pane_pid(session_name: str) -> int:
    """tmux's own pane_pid is the direct child tmux spawned for `CMD` --
    for `uv run cassini stats ...` that is the `uv` process itself, not the
    python interpreter actually running StatsApp (uv execs into a venv
    python as its OWN child, one level further down)."""
    out = subprocess.run(
        ["tmux", "list-panes", "-t", session_name, "-F", "#{pane_pid}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return int(out)


def _find_app_pid(pane_pid: int) -> int:
    """The direct child of `uv run`'s own pid whose command line is the
    actual `cassini stats` python process -- the one holding the Textual
    Driver's I/O threads this test is watching. Re-run after the STOP/CONT
    cycle too: a fixed implementation's os.execv() keeps this SAME pid (it
    replaces the process image in place), so calling this twice and
    comparing is exactly how pid-preservation gets proven."""
    child_pids = subprocess.run(
        ["pgrep", "-P", str(pane_pid)], capture_output=True, text=True, check=False
    ).stdout.split()
    for child in child_pids:
        cmd = subprocess.run(
            ["ps", "-p", child, "-o", "command="], capture_output=True, text=True, check=False
        ).stdout.strip()
        if "cassini" in cmd and "stats" in cmd:
            return int(child)
    raise AssertionError(f"no `cassini stats` child process found under uv's pid {pane_pid} (children: {child_pids})")


def _thread_count(pid: int) -> int:
    """`ps -M -p <pid>` header line excluded -- this is the exact counting
    approach cassini-2ap's own live investigation used to measure the leak
    (baseline 4 -> 6 after one STOP/CONT cycle -> 8 -> 10 -> 12 after three
    more), recorded in its notes. macOS `ps` does not surface Python thread
    *names* the way Linux's does, so total count is the portable proxy for
    "no duplicate 'textual-output'/'textual-input' pair survives" -- a
    return to baseline count IS the absence of a leaked pair, since nothing
    else in this app creates or destroys threads across a STOP/CONT cycle."""
    out = subprocess.run(["ps", "-M", "-p", str(pid)], capture_output=True, text=True, check=False).stdout
    lines = out.splitlines()
    return max(0, len(lines) - 1)


def _process_alive(pid: int) -> bool:
    return subprocess.run(["ps", "-p", str(pid)], capture_output=True, check=False).returncode == 0


@requires_tmux
class TestARawSigstopSigcontCycleDoesNotLeakDriverThreads:
    """SCENARIO: a raw, uncatchable SIGSTOP -- NOT Ctrl-Z. Ctrl-Z delivers
    SIGTSTP, which Textual's own _sigtstp_application handler intercepts and
    correctly tears down the driver's I/O threads before the process stops;
    that path is not the bug. SIGSTOP cannot be caught by anything, so it
    reaches the process exactly like the field's actual trigger (macOS App
    Nap / job-control / terminal-driven pause over a long-running session)
    did -- followed by SIGCONT, which is where cassini-2ap's confirmed
    upstream Textual defect (LinuxDriver unconditionally restarting its
    driver I/O threads on every SIGCONT, never checking for a still-live
    pair) does the actual damage.

    A cassini stats process must survive this cycle exactly as healthy as it
    started: same pid, thread count back at baseline, screen rendering
    normally -- not a second live driver thread pair piling on top of the
    first, silently, forever.
    """

    def test_pid_and_thread_count_and_render_survive_one_stop_cont_cycle(self, stats_cmd):
        with Session(stats_cmd, width=140, height=40) as s:
            wait_until(lambda: _fully_rendered(s.capture()), desc="initial render")

            pane_pid = _pane_pid(s.name)
            app_pid = _find_app_pid(pane_pid)
            baseline_threads = _thread_count(app_pid)
            assert baseline_threads > 0, f"could not read a thread count for pid {app_pid} via `ps -M`"

            # The raw, uncatchable signal itself -- bypasses Textual's own
            # SIGTSTP handler entirely, exactly as the field bug does.
            subprocess.run(["kill", "-STOP", str(app_pid)], check=True)
            time.sleep(1)
            subprocess.run(["kill", "-CONT", str(app_pid)], check=True)

            wait_until(
                lambda: _thread_count(app_pid) <= baseline_threads,
                desc=(
                    f"thread count returns to its pre-cycle baseline ({baseline_threads}) after one raw "
                    "STOP/CONT cycle -- currently it leaks to baseline+2 (one duplicate 'textual-output' "
                    "WriterThread + one duplicate 'textual-input' Thread) and never recovers on its own, "
                    "since the leaked pair is unreachable in-process and nothing asks it to stop"
                ),
            )

            assert _process_alive(app_pid), "the process died across the STOP/CONT cycle instead of recovering"

            # os.execv() replaces the process image in place -- same pid,
            # never a relaunch under a new one.
            post_pid = _find_app_pid(pane_pid)
            assert post_pid == app_pid, (
                f"pid changed from {app_pid} to {post_pid} across the STOP/CONT cycle -- recovery must replace "
                "the process image in place (os.execv), not relaunch under a new pid"
            )

            # cassini-76t: this check is the one place in this file that
            # actually touches the daemon (via the app's own box_stats()
            # poll), so it needs room for a transient SSH/probe blip on top
            # of a normal recovery -- StatsApp's 5.0s refresh interval leaves
            # only ~2 attempts once the STOP/CONT cycle's own ~1s+ overhead is
            # subtracted. It used to buy that room with timeout=20.0, an
            # override arguing for MORE time than the 12.0s default.
            # cassini-1b7 removed the whole category: the default is no longer
            # a budget to be topped up per call, it is a hang detector, and
            # this wait returns on the first successful poll like every other.
            wait_until(
                lambda: _fully_rendered(s.capture()),
                desc="screen re-renders normally after recovery",
            )
            pane = s.capture()
            assert "Kind" in pane and "Reclaimable" in pane, (
                f"screen was not left in a normal, fully-rendered state after the STOP/CONT cycle "
                f"(alt-screen/raw-mode wreckage instead of a clean re-render):\n{pane}"
            )
