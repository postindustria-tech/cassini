"""Drive a real terminal via tmux — the one thing a piped/headless pytest
process cannot give a TUI on its own. textual's own App.run_test() proves
the widgets update correctly; this proves the same app SURVIVES a real
PTY: renders at a real width, repaints on resize, and responds to the
actual key sequences a terminal delivers for 'q', Ctrl-C, Ctrl-Q.

Not a testing framework of its own — a thin wrapper over the `tmux` CLI,
because tmux already solves "give a program a real PTY and let me poke at
it from outside" and reimplementing that badly would be the second harness
this project's own conventions warn against writing.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable

from tests.ownership import creator_is_gone


def available() -> bool:
    return shutil.which("tmux") is not None


class TimeoutWaitingFor(AssertionError):
    """Raised by wait_until — an AssertionError so a caller that forgot to
    catch it fails the test with a message, not a bare timeout traceback."""


# pytest-<creator pid>-<8 hex>. The pid is what makes a leaked session
# sweepable; the uuid is what keeps two sessions in ONE process distinct.
_OURS = re.compile(r"^pytest-(\d+)-[0-9a-f]{8}$")


def sweep_abandoned_sessions() -> None:
    """Kill tmux sessions whose creating pytest process is gone.

    At SETUP, not teardown. Session.__exit__ cannot fire on SIGKILL, and an
    agent harness timing out mid-suite is exactly that — the argument
    cassini/lifecycle.py already makes for docker resources, applied to the one
    resource in this repo that was still relying on an exit hook alone
    (cassini-jvi).

    What makes this safe is what it REFUSES to touch. tmux has no labels, so the
    name is the only channel — but the name is ours to choose, so it carries the
    creator's pid, and the sweep acts on that pid checked against the real
    process table, never on the name itself. A name is a claim; a dead pid is a
    verified fact. That is the same standard cassini/reaper.py holds when it
    refuses a blanket prune, reached by a different route rather than excused.

    Consequences of that, all deliberate:
      - a session named pytest-<8 hex> (the shape before cassini-jvi) carries no
        pid, so nothing proves it is abandoned and it is left alone;
      - a session this harness did not create is never even a candidate;
      - a recycled pid reads as alive and the session survives another cycle.

    An age gate was considered and rejected. It cannot distinguish "abandoned"
    from "live but slow", and this machine runs concurrent agent sessions, so
    its failure mode is destroying a peer's live `cassini stats` TUI mid-run.
    Leaking one more cycle is the cheaper mistake.
    """
    listed = subprocess.run(
        ["tmux", "list-sessions", "-F", "#{session_name}"],
        capture_output=True,
        text=True,
        check=False,
    )
    # check=False and no returncode test: "no server running" is the normal
    # state of a clean machine, not an error this should raise over.
    for line in listed.stdout.splitlines():
        name = line.strip()
        match = _OURS.match(name)
        if match and creator_is_gone(match.group(1)):
            subprocess.run(["tmux", "kill-session", "-t", name], capture_output=True, check=False)


# Not a budget. wait_for_exit() returns AT the exit event, so this value is
# never consulted on a passing run; it exists only so a genuinely stuck app
# fails the test instead of hanging CI. Chosen ~30x the measured ~4.0s median
# render latency precisely so that no amount of machine contention can reach
# it -- which is the whole difference between this and the 12.0s budget
# cassini-mwx tuned and cassini-1b7 had to stop tuning.
HANG_AFTER = 120.0


class Session:
    """One tmux session running one command, torn down on exit even if the
    test raises — a leaked session is a process that outlives the test that
    started it, on the developer's own terminal multiplexer.
    """

    def __init__(self, cmd: str, *, width: int, height: int) -> None:
        sweep_abandoned_sessions()
        self.name = f"pytest-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._width = width
        self._height = height
        subprocess.run(
            ["tmux", "new-session", "-d", "-s", self.name, "-x", str(width), "-y", str(height), cmd],
            check=True,
        )

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc: object) -> None:
        # -t targets a session that may already be gone (the app quit and
        # tmux tore itself down, exactly like a real user's terminal would);
        # check=False because "already gone" is success here, not a failure
        # this context manager should raise over.
        subprocess.run(["tmux", "kill-session", "-t", self.name], capture_output=True, check=False)

    def capture(self, *, full_history: bool = False) -> str:
        """The pane's visible text, plain — no escape sequences, matching
        what a human actually SEES rather than the bytes that produced it.
        Empty string (not an error) once the session is gone: a test asking
        what the screen shows after the app quit is asking a real question,
        and "" is real evidence of that, not a fixture that needs faking.

        full_history=True adds scrollback (`-S -`), for a command that PRINTS
        AND EXITS rather than redrawing in place: cassini-mwx found a
        602-line `--once` JSON snapshot with a 500-row pane silently
        scrolled its own early keys (`host`, `cache`) out of the default
        visible-only capture once the box's own `runs` list grew past
        ~470 lines' worth of entries — a real defect that grows with the
        box's own state, not a magic-height guess would fix for long.
        Left opt-in rather than the new default: an interactive TUI redraws
        via cursor movement, not scroll, so its OLD frames sitting in
        scrollback would corrupt every "exactly one row" / "does not
        accumulate" assertion elsewhere in this file."""
        cmd = ["tmux", "capture-pane", "-t", self.name, "-p"]
        if full_history:
            cmd += ["-S", "-"]
        out = subprocess.run(cmd, capture_output=True, text=True, check=False)
        return out.stdout if out.returncode == 0 else ""

    def send_keys(self, keys: str) -> None:
        subprocess.run(["tmux", "send-keys", "-t", self.name, keys], check=False)

    def resize(self, *, width: int, height: int) -> None:
        subprocess.run(["tmux", "resize-window", "-t", self.name, "-x", str(width), "-y", str(height)], check=False)
        self._width, self._height = width, height

    def wait_for_exit(self, *, hang_after: float = HANG_AFTER) -> None:
        """Block until the command this session was given has finished.

        cassini-1b7. The five call sites this replaces each spelled out
        `wait_until(lambda: not s.is_alive(), timeout=<a number>, desc=...)`,
        and one of them passed `timeout=4` -- a third of the file's own
        measured ~4.0s median render latency, used as a speed assertion. Naming
        the wait once puts the bound in a single place where it can be reasoned
        about, instead of at five call sites where it reads as tunable.

        ## Why this polls, after an event-driven version was built and rejected

        tmux ships a real event primitive and the first implementation used it:
        append `; tmux wait-for -S <channel>` to the session's command and
        block on `tmux wait-for <channel>`. It worked, and its semantics were
        measured rather than assumed on tmux 3.7b -- returns in 2.03s for a 2s
        command, and 0.01s for a session that exited two seconds BEFORE anyone
        waited, because tmux remembers a signal with no listener.

        It was still the wrong trade. Signalling means the session runs one more
        command after the app quits, which changes the SESSION's lifetime and
        not just the app's -- and this file has a test literally named
        test_q_exits_cleanly_and_leaves_no_process_behind. With that version in
        place, one run of the serial batch hung here for the full 120s and could
        not be reproduced in nine subsequent runs (six of the quitting tests
        alone, three full batches). An unreproducible new failure mode is a bad
        price for returning up to 0.2s sooner, which no test needs.

        Polling was never the defect. The defect was a deadline set to an
        ESTIMATE OF HOW LONG THE APP TAKES -- 6.0s, then 12.0s -- which is a bet
        on how busy the machine will be. `hang_after` is not that bet: it is the
        point past which the app is stuck rather than slow. A passing run
        returns on the first poll after the app exits and never consults it.
        """
        deadline = time.monotonic() + hang_after
        while time.monotonic() < deadline:
            if not self.is_alive():
                return
            time.sleep(0.1)
        raise TimeoutWaitingFor(
            f"the command in tmux session {self.name} had not exited {hang_after}s after the wait "
            "began. This bound is a hang detector, not a budget -- a machine slow enough to reach "
            "it is not slow, it is stuck.\n"
            "Screen at the moment of the hang (empty means the session is already gone, which "
            "would make this a bug in the harness rather than in the app):\n"
            f"{self.capture()}"
        )

    def is_alive(self) -> bool:
        out = subprocess.run(["tmux", "has-session", "-t", self.name], capture_output=True, check=False)
        return out.returncode == 0


def wait_until(predicate: Callable[[], bool], *, timeout: float = HANG_AFTER, interval: float = 0.2, desc: str) -> None:
    """Poll for a screen state, with a deadline that is a HANG DETECTOR rather
    than a budget.

    Polling is correct here and is not what cassini-1b7 was about: tmux offers
    no repaint notification, so "the screen now shows X" genuinely has no event
    to subscribe to, unlike "the app exited" (see Session.wait_for_exit).

    What was wrong was what the number MEANT. 6.0s, then 12.0s (cassini-mwx),
    were both estimates of how long a render takes — 1.5x and 3x a measured
    ~4.0s median. An estimate of duration is a bet on how busy the machine will
    be, and the machine gets a vote. cassini-mwx lost that bet at 6.0s and
    cassini-1b7 lost it again at 12.0s, which is why the answer is not 24.0s.

    HANG_AFTER instead asks a different question: not "how long should this
    take?" but "past what point is the app not slow, but stuck?". A passing run
    returns on the first true poll and never consults it, so a large value costs
    nothing; only a genuinely hung app pays it, and no amount of contention can
    reach it.

    What this deliberately does NOT do (cassini-1b7's review, finding 2): it
    will not notice a real performance regression — a first render silently
    going 4s -> 60s passes. That is accepted rather than mitigated, because the
    old 12.0s did not usefully notice either; it produced intermittent reds,
    and reading a perf regression out of a coin flip is the mistake that
    produced two rounds of retuning. Performance wants a measurement that
    reports, not a test that fails at random."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise TimeoutWaitingFor(f"timed out after {timeout}s waiting for: {desc}")
