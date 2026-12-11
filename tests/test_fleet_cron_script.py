"""scripts/fleet-cron.sh: the example cron entry that runs the fleet controller (cassini-9rx5.23).

example is always on, so its crontab runs `cassini fleet reconcile --apply`
every two minutes (docs/architecture/fleet.md, "Controller"). A copy that takes
longer than a tick must not overlap the next one, so the entry runs under
`flock -n` on a lock file, and each tick logs to a file the operator can
tail. One script installs the entry and removes it. Without --apply it
only prints what it would change.

The same crontab rebakes the fleet image (cassini-9rx5.41): weekly, and
hourly with `cassini fleet bake --if-changed`, which bakes only when
salesagent main's build inputs moved since the pool's newest ready image.
Both rebake lines run the script's own `rebake` action under their own lock,
so a bake of half an hour never holds up reconcile. `rebake` runs the bake
once per pool and decides nothing: the command resolves salesagent from its
profile, computes the inputs digest, and holds inputs whose bake failed
(cassini-2i57.17, tests/test_fleet_rebake.py); without --apply it is a dry
run.

Every test runs the real script with a fake `crontab` and `cassini` first
on PATH and HOME in a temporary directory, so no test reads or writes a
real crontab. `flock` is the real one wherever one is on PATH (Linux).
macOS ships none, so there a stand-in takes the same lock the real one
does, flock(2) on the lock file. Either way a tick that finds the lock
taken meets a lock an earlier tick really holds, its controller still
running. The acceptance test hands the command a tick ran to the real
cassini, against the fake fleet world, with salesagent a local repository
(tests/fleet_salesagent.py); nothing is fetched from the network.

The questions, and the tests that answer them:

    what does the dry run show?                   the exact line, the flock, the lock, the log; nothing written
    what does --apply leave?                      the line once, every other line kept
    run twice?                                    still once
    remove?                                       only the fleet's line goes
    does the line work under cron's sh?           logs each tick and its exit status
    a tick while the last one still runs?         skipped, and the log says so (exit 75)
    the state directory went?                     the next tick makes it again
    no cassini or no flock on PATH?               refused, nothing written
    when does the image rebake?                   weekly, and hourly with --if-changed; own lock and log
    what does a rebake tick run?                  the bake once per pool, its flags only; no state of its own
    one pool failed, another refused?             every pool tried; exit 1, as the bake's own table says
    which git does the bake run?                  the one the install found, though cron's PATH is /usr/bin:/bin
    rebake without --apply?                       a dry run of the bake
    the tick and the same bake by hand?           the same decision at every step, a failed attempt included
    do the logs grow forever? (cassini-9rx5.24)   no: a tick finding its log past 10 MiB moves it to <log>.1
                                                  first, replacing the one there; a failed move still ticks
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "fleet-cron.sh"
# The statuses a builder the fake world creates reports on successive
# listings: it boots, runs its cloud-init, and powers itself off.
BOOTS_AND_POWERS_OFF = ["initializing", "running", "running", "off"]
MARKER = "# cassini-fleet-reconcile"
REBAKE_MARKER = "# cassini-fleet-rebake"
REAP_MARKER = "# cassini-fleet-reap"
# The size past which a line moves its log aside before its tick appends
# (cassini-9rx5.24): 10 MiB.
LOG_BOUND = 10 * 1024 * 1024


def _bounded(log: Path) -> str:
    """The clause each line runs before its tick: a log past LOG_BOUND
    moves to <log>.1, replacing the one there. It always succeeds, so a
    rename that fails never stops the tick."""
    return f"{{ [ ! -f {log} ] || [ $(wc -c < {log}) -le {LOG_BOUND} ] || mv -f {log} {log}.1 || true; }}"


# The real flock, where one is on PATH.
REAL_FLOCK = shutil.which("flock")
# Where none is (macOS): `flock [-n] [-E <code>] <lock> <command...>` as
# util-linux's flock(1) runs it. It takes flock(2) on <lock>, creating the
# file, and holds it while <command> runs; with -n, while another process
# holds it, it exits <code> (1 by default) and runs nothing.
FLOCK_STAND_IN = """
import fcntl, os, sys

args, code, wait = sys.argv[1:], 1, True
while args[0].startswith("-"):
    flag = args.pop(0)
    if flag == "-n":
        wait = False
    elif flag == "-E":
        code = int(args.pop(0))
    else:
        sys.exit(f"flock stand-in: unexpected {flag}")
lock, command = args[0], args[1:]
fd = os.open(lock, os.O_RDONLY | os.O_CREAT, 0o644)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
except BlockingIOError:
    sys.exit(code)
os.set_inheritable(fd, True)
os.execvp(command[0], command)
"""


def _exe(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class Example:
    """HOME, a crontab the fake `crontab` keeps in a file, and the tools."""

    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.table = tmp_path / "crontab.txt"
        _exe(
            self.bin / "crontab",
            f'table="{self.table}"\n'
            'case "$1" in\n'
            '  -l) [ -f "$table" ] || { echo "no crontab for $(id -un)" >&2; exit 1; }; cat "$table" ;;\n'
            '  -) cat > "$table" ;;\n'
            '  *) echo "fake crontab: unexpected $*" >&2; exit 2 ;;\n'
            "esac\n",
        )
        flock = self.bin / "flock"
        if REAL_FLOCK:
            flock.symlink_to(REAL_FLOCK)
        else:
            flock.write_text(f"#!{sys.executable} -I\n{FLOCK_STAND_IN}")
            flock.chmod(flock.stat().st_mode | stat.S_IXUSR)
        # With FAKE_CASSINI_HOLD=<path>, it says it started (<path>.started)
        # and keeps running, as a long tick's controller does, until <path>
        # exists or a minute has passed.
        # It exits FAKE_CASSINI_EXIT, or for a call with `--pool burst` or
        # `--pool spot` FAKE_CASSINI_EXIT_BURST or FAKE_CASSINI_EXIT_SPOT
        # when set; with FAKE_CASSINI_SHOW_GIT it says which git its PATH
        # finds.
        _exe(
            self.bin / "cassini",
            'echo "fake cassini $*"\n'
            '[ -z "${FAKE_CASSINI_SHOW_GIT:-}" ] || echo "fake cassini git=$(command -v git)"\n'
            'if [ -n "${FAKE_CASSINI_HOLD:-}" ]; then\n'
            '  : > "$FAKE_CASSINI_HOLD.started"\n'
            "  n=0\n"
            '  while [ ! -e "$FAKE_CASSINI_HOLD" ] && [ "$n" -lt 1200 ]; do sleep 0.05; n=$((n + 1)); done\n'
            "fi\n"
            'code="${FAKE_CASSINI_EXIT:-0}" pool="" previous=""\n'
            'for arg in "$@"; do [ "$previous" != "--pool" ] || pool="$arg"; previous="$arg"; done\n'
            'case "$pool" in\n'
            '  burst) code="${FAKE_CASSINI_EXIT_BURST:-$code}" ;;\n'
            '  spot) code="${FAKE_CASSINI_EXIT_SPOT:-$code}" ;;\n'
            "esac\n"
            'exit "$code"\n',
        )
        # The real git, under this PATH, so the line names one path for it.
        (self.bin / "git").symlink_to(shutil.which("git") or "/usr/bin/git")
        self.bash = shutil.which("bash", path=f"{self.bin}:/usr/bin:/bin")
        self.state = self.home / ".local" / "state" / "cassini"
        self.lock = self.state / "fleet-reconcile.lock"
        self.log = self.state / "fleet-reconcile.log"
        self.bake_lock = self.state / "fleet-bake.lock"
        self.bake_log = self.state / "fleet-bake.log"
        self.reap_lock = self.state / "fleet-reap.lock"
        self.reap_log = self.state / "fleet-reap.log"

    def env(self) -> dict[str, str]:
        drop = ("XDG_STATE_HOME", "CASSINI_BIN", "FLOCK_BIN", "GIT_BIN", "BASH_BIN")
        env = {k: v for k, v in os.environ.items() if k not in drop and not k.startswith("GIT_")}
        env["HOME"] = str(self.home)
        env["PATH"] = f"{self.bin}:/usr/bin:/bin"
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        return env

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            capture_output=True,
            text=True,
            env={**self.env(), **env},
            timeout=60,
            check=False,
        )

    def line(self) -> str:
        return (
            f"*/2 * * * * mkdir -p {self.state} && {_bounded(self.log)} && "
            f'{{ echo "== $(date -u)"; {self.bin / "flock"} -n -E 75 {self.lock} '
            f'{self.bin / "cassini"} fleet reconcile --apply; echo "== exit $?"; }} >> {self.log} 2>&1 {MARKER}'
        )

    def rebake_lines(self, *pools: str) -> list[str]:
        """The weekly and the hourly rebake lines, in that order."""
        passed = "".join(f" --pool {pool}" for pool in pools)
        rebake = (
            f"CASSINI_BIN={self.bin / 'cassini'} GIT_BIN={self.bin / 'git'} {self.bin / 'flock'} -n -E 75 "
            f"{self.bake_lock} {self.bash} {SCRIPT} rebake"
        )
        return [
            f"{when} mkdir -p {self.state} && {_bounded(self.bake_log)} && "
            f'{{ echo "== $(date -u)"; {rebake}{flags}{passed}; echo "== exit $?"; }} '
            f">> {self.bake_log} 2>&1 {REBAKE_MARKER}"
            for when, flags in (("37 3 * * 0", " --apply"), ("7 * * * *", " --if-changed --apply"))
        ]

    def reap_line(self) -> str:
        return (
            f"1-59/2 * * * * mkdir -p {self.state} && {_bounded(self.reap_log)} && "
            f'{{ echo "== $(date -u)"; {self.bin / "flock"} -n -E 75 {self.reap_lock} '
            f'{self.bin / "cassini"} fleet reap --apply; echo "== exit $?"; }} >> {self.reap_log} 2>&1 {REAP_MARKER}'
        )

    def lines(self, *pools: str) -> list[str]:
        return [self.line(), *self.rebake_lines(*pools), self.reap_line()]

    def crontab(self) -> list[str]:
        return self.table.read_text().splitlines() if self.table.exists() else []


@pytest.fixture
def example(tmp_path) -> Example:
    return Example(tmp_path)


def test_the_dry_run_prints_the_exact_line_the_flock_and_the_lock_and_writes_nothing(example):
    done = example.run("install")

    assert done.returncode == 0, done.stderr
    out = done.stdout
    for line in example.lines():
        assert line in out.splitlines()
    assert f"flock: {example.bin / 'flock'}" in out
    assert f"bake lock: {example.bake_lock}" in out and f"bake log: {example.bake_log}" in out
    assert f"lock: {example.lock}" in out
    assert f"log: {example.log}" in out
    assert "dry run" in out and "--apply" in out
    assert not example.table.exists()
    assert not example.state.exists()


def test_install_with_apply_adds_the_line_once_and_keeps_every_other_line(example):
    example.table.write_text("MAILTO=owner\n*/15 * * * * /usr/bin/true # someone else's\n")

    first = example.run("install", "--apply")
    second = example.run("install", "--apply")

    assert first.returncode == 0 and second.returncode == 0, first.stderr + second.stderr
    assert example.crontab() == ["MAILTO=owner", "*/15 * * * * /usr/bin/true # someone else's", *example.lines()]
    assert "already installed" in second.stdout
    assert example.state.is_dir()


def test_install_replaces_an_older_fleet_line(example):
    example.table.write_text(f"*/5 * * * * /old/cassini fleet reconcile --apply {MARKER}\n")

    dry = example.run("install")
    assert "/old/cassini" in dry.stdout and example.crontab()[0].startswith("*/5")

    example.run("install", "--apply")
    assert example.crontab() == example.lines()


def test_remove_takes_out_only_the_fleets_line(example):
    example.table.write_text("MAILTO=owner\n")
    example.run("install", "--apply")

    dry = example.run("remove")
    assert dry.returncode == 0 and all(line in dry.stdout for line in example.lines())
    assert len(example.crontab()) == 5

    done = example.run("remove", "--apply")
    assert done.returncode == 0, done.stderr
    assert example.crontab() == ["MAILTO=owner"]
    again = example.run("remove", "--apply")
    assert again.returncode == 0 and "not installed" in again.stdout


def _command(example: Example, marker: str = MARKER, when: str | None = None) -> str:
    """The installed line's command. `when` picks one of several lines by
    its schedule."""
    [installed] = [
        line for line in example.crontab() if marker in line and (when is None or line.startswith(when + " "))
    ]
    return installed.split(" ", 5)[5]


def _tick(example: Example, marker: str = MARKER, when: str | None = None, **env: str) -> str:
    """Run the installed line's command the way cron does: through /bin/sh."""
    command = _command(example, marker, when)
    subprocess.run(["/bin/sh", "-c", command], env={**example.env(), **env}, timeout=120, check=False)
    logs = {MARKER: example.log, REBAKE_MARKER: example.bake_log, REAP_MARKER: example.reap_log}
    return logs[marker].read_text()


@contextlib.contextmanager
def _a_tick_still_running(
    example: Example, marker: str = MARKER, when: str | None = None, **env: str
) -> Iterator[None]:
    """A tick cron started, whose controller is still running, and so
    still holds the tick's lock, until the block ends."""
    release = example.home.parent / "release-the-running-tick"
    started = Path(f"{release}.started")
    command = _command(example, marker, when)
    tick = subprocess.Popen(["/bin/sh", "-c", command], env={**example.env(), **env, "FAKE_CASSINI_HOLD": str(release)})
    try:
        deadline = time.monotonic() + 60
        while not started.exists():
            assert tick.poll() is None, "the running tick ended before its controller started"
            assert time.monotonic() < deadline, "the running tick's controller never started"
            time.sleep(0.05)
        yield
    finally:
        release.touch()
        try:
            tick.wait(timeout=60)
        except subprocess.TimeoutExpired:
            tick.kill()
            tick.wait()


def _without_dates(log: str) -> list[str]:
    """The log's lines, less the `== <date>` each tick starts with."""
    return [line for line in log.splitlines() if not line.startswith("== ") or line.startswith("== exit ")]


def test_each_tick_logs_the_time_the_controllers_output_and_its_exit(example):
    example.run("install", "--apply")

    log = _tick(example)
    assert "fake cassini fleet reconcile --apply" in log
    assert log.splitlines()[0].startswith("== ") and log.splitlines()[-1] == "== exit 0"

    log = _tick(example, FAKE_CASSINI_EXIT="1")
    assert log.splitlines()[-1] == "== exit 1"


def test_a_tick_after_the_state_directory_went_makes_it_again_and_still_runs(example):
    """The lock and the log live in the state directory. A tick that found
    it gone (a cleaned ~/.local/state) used to fail on the redirect before
    anything ran, every two minutes, with nothing logged and nothing
    deleted (cassini-9rx5.29)."""
    example.run("install", "--apply")
    shutil.rmtree(example.state)

    log = _tick(example)

    assert "fake cassini fleet reconcile --apply" in log
    assert log.splitlines()[-1] == "== exit 0"


def test_a_tick_while_the_last_one_still_holds_the_lock_is_skipped_and_logged(example):
    """The last tick holds the lock for as long as its controller runs, so
    the next one exits 75 at once and starts no controller of its own."""
    example.run("install", "--apply")

    with _a_tick_still_running(example):
        log = _tick(example)

        assert _without_dates(log) == ["fake cassini fleet reconcile --apply", "== exit 75"]

    assert _without_dates(example.log.read_text()) == [
        "fake cassini fleet reconcile --apply",
        "== exit 75",
        "== exit 0",
    ]


def test_no_cassini_on_path_is_refused_and_nothing_is_written(example):
    (example.bin / "cassini").unlink()

    done = example.run("install", "--apply")

    assert done.returncode != 0 and "cassini" in done.stderr
    assert not example.table.exists()


def test_a_flock_that_is_not_there_is_refused_and_nothing_is_written(example, tmp_path):
    """macOS has no flock, and cron would run a line naming one that is
    missing every two minutes, failing each time, with nothing deleted."""
    done = example.run("install", "--apply", FLOCK_BIN=str(tmp_path / "no-flock-here"))

    assert done.returncode != 0 and "flock" in done.stderr
    assert not example.table.exists()


def test_an_unknown_argument_is_refused(example):
    done = example.run("install", "--aply")
    assert done.returncode != 0 and "--aply" in done.stderr
    assert not example.table.exists()


# --- the rebake (cassini-9rx5.41, cassini-2i57.17) -------------------------------------------

WEEKLY = "37 3 * * 0"
HOURLY = "7 * * * *"


def _bakes(log: str) -> list[list[str]]:
    """The arguments of every `cassini fleet bake` the fake cassini ran."""
    return [line.split()[4:] for line in log.splitlines() if line.startswith("fake cassini fleet bake")]


def test_the_image_rebakes_weekly_and_hourly_when_salesagents_build_inputs_changed(example):
    """Weekly: base images and the OS move under fixed lock files.
    Hourly: only when main's build inputs moved (--if-changed). Each
    under the bake's own lock and log, so reconcile keeps its two minutes."""
    assert example.run("install", "--apply").returncode == 0

    rebakes = [line for line in example.crontab() if REBAKE_MARKER in line]

    assert rebakes == example.rebake_lines()
    weekly, hourly = rebakes
    assert weekly.startswith(WEEKLY + " ") and "--if-changed" not in weekly
    assert hourly.startswith(HOURLY + " ") and "rebake --if-changed --apply" in hourly
    for line in rebakes:
        assert f"-n -E 75 {example.bake_lock} " in line and f">> {example.bake_log} " in line
        assert str(example.lock) not in line and str(example.log) not in line


def test_install_names_the_pools_each_rebake_bakes(example):
    assert example.run("install", "--pool", "burst", "--pool", "spot", "--apply").returncode == 0
    assert example.crontab() == example.lines("burst", "spot")


@pytest.mark.parametrize("pool", ["Burst", "a b", "x;y", ""])
def test_a_pool_that_is_not_a_pool_name_is_refused(example, pool):
    done = example.run("install", "--pool", pool, "--apply")
    assert done.returncode != 0 and "pool" in done.stderr
    assert not example.table.exists()


def test_a_tick_runs_the_bake_once_per_pool_with_its_flags_and_nothing_else(example):
    """The command decides whether to bake and what (cassini-2i57.17): the
    tick hands it no commit, no inputs digest, and no record of its own."""
    example.run("install", "--pool", "burst", "--pool", "spot", "--apply")

    _tick(example, REBAKE_MARKER, WEEKLY)
    log = _tick(example, REBAKE_MARKER, HOURLY)

    assert _bakes(log) == [
        ["--pool", "burst", "--apply"],
        ["--pool", "spot", "--apply"],
        ["--pool", "burst", "--if-changed", "--apply"],
        ["--pool", "spot", "--if-changed", "--apply"],
    ]
    assert log.splitlines()[-1] == "== exit 0"


def test_without_a_pool_a_tick_bakes_the_bakes_own_default_pool(example):
    example.run("install", "--apply")
    assert _bakes(_tick(example, REBAKE_MARKER, HOURLY)) == [["--if-changed", "--apply"]]


def test_a_tick_after_a_failed_one_asks_the_bake_again_and_leaves_no_state_of_its_own(example):
    """Holding the inputs a failed bake tried is the command's decision
    (cassini-2i57.17): a tick that kept its own record would skip the
    next hour without asking it, and decide apart from a bake by hand."""
    example.run("install", "--pool", "burst", "--apply")

    failed = _tick(example, REBAKE_MARKER, HOURLY, FAKE_CASSINI_EXIT="1")
    assert failed.splitlines()[-1] == "== exit 1"
    log = _tick(example, REBAKE_MARKER, HOURLY)

    assert len(_bakes(log)) == 2 and log.splitlines()[-1] == "== exit 0"
    assert sorted(p.name for p in example.state.iterdir()) == ["fleet-bake.lock", "fleet-bake.log"]


def test_rebake_without_apply_is_a_dry_run_of_the_bake(example):
    done = example.run("rebake", "--if-changed")

    assert done.returncode == 0, done.stderr
    assert _bakes(done.stdout) == [["--if-changed"]]
    assert "dry run" in done.stdout


def test_a_failed_bake_fails_the_rebake_after_every_pool_was_tried(example):
    done = example.run("rebake", "--pool", "burst", "--pool", "spot", FAKE_CASSINI_EXIT="1")
    assert done.returncode == 1
    assert len(_bakes(done.stdout)) == 2


@pytest.mark.parametrize(
    ("burst", "spot", "rebake"),
    [("1", "2", 1), ("2", "1", 1), ("2", "0", 2), ("0", "2", 2), ("0", "0", 0)],
)
def test_the_rebake_exits_by_the_bakes_table_a_failure_over_a_refusal(example, burst, spot, rebake):
    """fleet/exits.py: a command that both failed and refused exits 1, so
    a rebake whose one pool failed and another refused does too, in either
    order."""
    done = example.run(
        "rebake",
        "--pool",
        "burst",
        "--pool",
        "spot",
        "--apply",
        FAKE_CASSINI_EXIT_BURST=burst,
        FAKE_CASSINI_EXIT_SPOT=spot,
    )

    assert done.returncode == rebake, done.stdout + done.stderr
    assert len(_bakes(done.stdout)) == 2


def test_a_tick_hands_the_bake_the_git_the_install_found(example, tmp_path):
    """Cron's PATH is /usr/bin:/bin, and the bake runs git itself
    (cassini-2i57.17): the git the install resolved goes first on it."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "git").symlink_to(shutil.which("git") or "/usr/bin/git")
    example.run("install", "--apply", GIT_BIN=str(elsewhere / "git"))

    log = _tick(example, REBAKE_MARKER, HOURLY, FAKE_CASSINI_SHOW_GIT="1")

    assert f"fake cassini git={elsewhere / 'git'}" in log.splitlines()


def test_a_rebake_tick_while_a_bake_still_holds_its_lock_is_skipped(example):
    """The weekly and the hourly line take the one bake lock, so an hourly
    tick during the weekly bake bakes nothing."""
    example.run("install", "--apply")

    with _a_tick_still_running(example, REBAKE_MARKER, WEEKLY):
        log = _tick(example, REBAKE_MARKER, HOURLY)

        assert len(_bakes(log)) == 1 and log.splitlines()[-1] == "== exit 75"

    log = example.bake_log.read_text()
    [weekly] = _bakes(log)
    assert "--if-changed" not in weekly
    assert _without_dates(log)[-2:] == ["== exit 75", "== exit 0"]


def test_no_git_on_path_is_refused_and_nothing_is_written(example, tmp_path):
    done = example.run("install", "--apply", GIT_BIN=str(tmp_path / "no-git-here"))
    assert done.returncode != 0 and "git" in done.stderr
    assert not example.table.exists()


def test_the_cron_tick_and_the_same_command_by_hand_decide_the_same_a_failed_attempt_included(example, world):
    """The acceptance of cassini-2i57.17. The hourly tick runs `cassini
    fleet bake --pool burst --if-changed --apply`, and so does an operator
    by hand. The command the tick ran, given to the real cassini against the
    fake world, decides at every step as the operator's own typing of it
    does: it is the one command, and the tick adds nothing to it. One
    sequence: a first bake; main moving in a file no cached layer reads; a
    lock file moving, whose bake fails; the next hour, which holds those
    inputs; the weekly bake, which tries them again; and the hour after."""
    repo = world.salesagent()
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    example.run("install", "--pool", "burst", "--apply")
    by_hand = ["--pool", "burst", "--if-changed", "--apply"]

    def ticked(when: str) -> list[str]:
        [args] = _bakes(_tick(example, REBAKE_MARKER, when))[-1:]
        return args

    def decided(args: list[str]) -> tuple[str | None, bool, bool]:
        payload = world.json("bake", *args)
        return payload["skipped"], payload["baked_image"] is not None, payload["error"] is not None

    def hour() -> tuple[str | None, bool, bool]:
        args = ticked(HOURLY)
        assert args == by_hand
        return decided(args)

    assert hour() == (None, True, False)
    repo.commit("docs", {"README.md": "more\n"})
    assert hour() == ("up-to-date", False, False)
    assert decided(by_hand) == ("up-to-date", False, False)
    repo.commit("lock", {"uv.lock": "version = 9\n"})
    world.update(snapshot_fail="image quota exceeded")
    assert hour() == (None, False, True)
    world.update(snapshot_fail=None)
    assert hour() == ("failed-attempt", False, False)
    assert decided(by_hand) == ("failed-attempt", False, False)
    weekly = ticked(WEEKLY)
    assert weekly == ["--pool", "burst", "--apply"]
    assert decided(weekly) == (None, True, False)
    assert hour() == ("up-to-date", False, False)
    assert len(world.created()) == 3
    [newest] = [i for i in world.images().values() if i["labels"]["cassini.salesagent-commit"] == repo.head]
    assert newest["ready"]


# --- the logs are bounded (cassini-9rx5.24) ------------------------------------------------
#
# Reconcile appends every two minutes and the rebake every hour, and nothing
# trimmed either log: an operator had to. Each line now moves its log to
# <log>.1 before its tick appends, once the log is past LOG_BOUND, so a log
# and the one before it hold at most about twice that.


def _past_the_bound(log: Path) -> str:
    """Fill `log` with old ticks until it is one line past LOG_BOUND, and
    return what it holds."""
    line = "== exit 0 (an older tick)\n"
    text = line * (LOG_BOUND // len(line) + 1)
    assert len(text) > LOG_BOUND
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(text)
    return text


def _older(log: Path) -> str:
    """What the log one move before `log` holds, `<log>.1`."""
    older = Path(f"{log}.1")
    assert older.is_file(), f"no {older}: the log was never moved aside"
    return older.read_text()


def test_a_tick_that_finds_its_log_past_the_bound_moves_it_aside_and_starts_a_new_one(example):
    example.run("install", "--apply")
    old = _past_the_bound(example.log)

    log = _tick(example)

    assert _older(example.log) == old
    assert log.splitlines()[0].startswith("== ") and "older tick" not in log
    assert _without_dates(log) == ["fake cassini fleet reconcile --apply", "== exit 0"]


def test_a_log_at_the_bound_is_appended_to_and_kept(example):
    example.run("install", "--apply")
    example.state.mkdir(parents=True, exist_ok=True)
    old = "x" * (LOG_BOUND - 1) + "\n"
    example.log.write_text(old)

    log = _tick(example)

    assert log.startswith(old)
    assert _without_dates(log[len(old) :]) == ["fake cassini fleet reconcile --apply", "== exit 0"]
    assert not Path(f"{example.log}.1").exists()


def test_a_second_move_replaces_the_first_so_one_older_log_is_kept(example):
    example.run("install", "--apply")
    _past_the_bound(example.log)
    _tick(example)
    second = _past_the_bound(example.log)

    _tick(example)

    assert _older(example.log) == second
    assert sorted(p.name for p in example.state.iterdir()) == [
        "fleet-reconcile.lock",
        "fleet-reconcile.log",
        "fleet-reconcile.log.1",
    ]


@pytest.mark.parametrize("when", [WEEKLY, HOURLY])
def test_each_rebake_line_bounds_the_bake_log_the_same_way(example, when):
    example.run("install", "--apply")
    old = _past_the_bound(example.bake_log)

    log = _tick(example, REBAKE_MARKER, when)

    assert _older(example.bake_log) == old
    assert len(_bakes(log)) == 1 and log.splitlines()[-1] == "== exit 0"
    assert "older tick" not in log


def test_a_move_that_fails_still_runs_the_tick_which_appends(example):
    """A rename refused (here a failing `mv` first on the line's PATH) must
    not stop the controller, as a missing state directory once stopped
    every tick (cassini-9rx5.29): the log stays where it is and the tick
    appends to it."""
    example.run("install", "--apply")
    old = _past_the_bound(example.log)
    _exe(example.bin / "mv", 'echo "mv: refused" >&2\nexit 1\n')

    log = _tick(example)

    assert log.startswith(old)
    assert _without_dates(log[len(old) :]) == ["fake cassini fleet reconcile --apply", "== exit 0"]
    assert not Path(f"{example.log}.1").exists()


def test_the_dry_run_names_the_bound_and_where_a_full_log_goes(example):
    out = example.run("install").stdout

    assert f"{example.log}.1" in out and f"{example.bake_log}.1" in out
    assert "10 MiB" in out


def test_help_prints_the_whole_header_and_nothing_after_it(example):
    """--help prints the header by a line range, which has to move with it."""
    header = []
    for line in SCRIPT.read_text().splitlines()[1:]:
        if not line.startswith("#"):
            break
        header.append(line)

    done = example.run("--help")

    assert done.returncode == 0 and done.stdout.splitlines() == header


def test_provider_expiry_tick_runs_while_main_controller_tick_is_blocked(example):
    assert example.run("install", "--apply").returncode == 0
    with _a_tick_still_running(example):
        log = _tick(example, REAP_MARKER)
        assert "fake cassini fleet reap --apply" in log
        assert log.splitlines()[-1] == "== exit 0"
        assert str(example.lock) not in example.reap_line()


def test_provider_expiry_log_is_bounded_like_other_scheduler_logs(example):
    assert example.run("install", "--apply").returncode == 0
    example.reap_log.write_text("x" * (LOG_BOUND + 1))
    _tick(example, REAP_MARKER)
    assert example.reap_log.with_suffix(".log.1").stat().st_size == LOG_BOUND + 1
    assert example.reap_log.stat().st_size < 1000
