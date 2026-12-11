"""The boxes a fleet test's `cassini run` reserves its run slot on (cassini-9rx5.43).

Before it syncs, `cassini run` reserves a run slot on the machine placement
chose: cassini/boxslots.py pipes cassini/slots.py to `python3 -` on that
machine over `runtime.run_remote(host=...)`, and the script takes the slot
under the slot file's `flock` on the box's own filesystem. A fleet test has
no box to reach, so this stands in for the transport at that one seam: each
machine (by the host the caller names) is a directory of its own under the
test's tmp dir, and the script's own entry point, `slots.main()`, runs there
in-process on the box's clock (`now`), which a test moves to age a
reservation. Everything the script decides is the real code's.

A machine's run-slot cap is what its provisioning wrote to `.slots/.cap`
(a fleet server's cloud-init writes its pool's `runs_per_server`): `caps`
sets it per machine, `default_cap` for every other one, and a machine with
neither has none, so the script provisions the count `cassini run` hands
it. Either way the script admits a run against the limit `cassini run`
hands it, the placed machine's max_runs (cassini-2i57.3).

`start_supervisor(host, run_id, machine_max_runs)` is what a supervisor does
first on that box: slots.acquire(), on the box's clock, never waiting
(`wait=False`), against the limit its launch carried (cassini-2i57.22;
none, the box's cap), and
holding the slot it got until the test ends, as a live run would, or until
`end_supervisor(host, run_id)` ends that run, which lets the slot go as a
finished run's supervisor does. A
supervisor that would have had to wait is recorded in `waited`, not raised,
so a test can say "no box queued a run" as an assertion. With `kind`, the
supervisor records which run and kind holds its slot, as the current
supervisor does; without it, it records nothing, as a supervisor whose
slots.py predates feature/fleet's merge to main does, which a box runs when
a launch built its image from a source cache that could not refresh
(cassini-2i57.25, cassini-2i57.68).

The delete gate fences a machine through the same script too, its `fence`,
`last` and `unfence` verbs (cassini-2i57.9): the box's `.slots/draining`.
`fence(host)` reads it back, `before[verb]` runs something on the box just
before the script's next run of that verb there (a run taking a slot
between a deletion's two readings), `answer_lost[verb]` loses the answer of
its next run on the way back (the box did the work; the caller sees ssh's
255), `cannot_connect[verb]` fails its next run before it reaches the box
(ssh's 255 again, the box untouched), `raise_after[verb]` raises from the
transport after its next run (the box did the work, no exit status), and
`hold_like_old_supervisor(host)` takes a slot the way that older supervisor
does, with no admission lock and no look at the fence.

The look reads each machine's run slots through the same script, its
`list` verb, and it reads every machine at once, in threads. One script
runs at a time here, because its answer is caught by swapping the process's
one stdout.

What the transport may carry is the fake's contract: the slot script, piped
in whole, to the machine the caller names, and nothing else. A script sent
with no machine named would run on whatever REMOTE_TEST_HOST says at that
moment, which is how a reservation once reached the chosen box: main's
`_asking` rewrote the process's host around the call (cassini-2i57.10). So
every verb names its machine (`host=`), and the environment each script
saw is kept in `environ`, for a test to say nothing was rewritten around
it. `cassini run` catches every exception its
transport raises, as it must for a real ssh failure, and goes ahead
unreserved, so a refusal raised here alone would pass every test that does
not check the reservation (the review's TQ-05). Each refusal is recorded
too, and tests/conftest.py's `_fake_boxes_keep_their_contract` fails the
test at teardown for any FakeBoxes made during it that refused something
(`contract_kept`), as `_no_reads_of_the_owners_home` does for a home read.
"""

from __future__ import annotations

import contextlib
import fcntl
import io
import os
import shlex
import subprocess
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from cassini import lifecycle, model, runtime, slots

SLOTS_SOURCE = Path(slots.__file__).read_text()

# Every FakeBoxes made during the running test, checked at its teardown
# (contract_kept).
_MADE: list[FakeBoxes] = []


class FakeBoxes:
    def __init__(
        self,
        root: Path,
        caps: dict[str, int] | None = None,
        default_cap: int | None = None,
        now: float = 1_800_000_000.0,
    ) -> None:
        self.root = root
        self.caps = dict(caps or {})
        # The cap of every machine `caps` does not name; None for none.
        self.default_cap = default_cap
        # The boxes' clock, in seconds since the epoch.
        self.now = now
        # The box path `cassini run` names: model.run_root(), the default
        # /srv/sa-runs unless REMOTE_TEST_BASE moves it.
        self.base = model.run_root()
        # (host, argv after `python3 -`) for each script run, in order.
        self.calls: list[tuple[str, list[str]]] = []
        # The process environment as each of those scripts saw it, in the
        # same order (cassini-2i57.10).
        self.environ: list[dict[str, str]] = []
        # host -> what the box answers instead of running the script.
        self.broken: dict[str, subprocess.CompletedProcess] = {}
        # verb -> what happens on the box just before the script runs that
        # verb there, once (cassini-2i57.9): a supervisor that ignores the
        # fence taking a slot, say, between a deletion's two readings.
        self.before: dict[str, Callable[[str], None]] = {}
        # verb -> what ssh says when the answer of the script's next run of
        # that verb is lost on the way back, once: the box did the work, and
        # the caller sees exit 255 and no reply (a take that timed out after
        # the box made the fence, say).
        self.answer_lost: dict[str, str] = {}
        # verb -> what ssh says when it cannot connect for the script's next
        # run of that verb, once: the box never sees it.
        self.cannot_connect: dict[str, str] = {}
        # verb -> what the transport raises after the script's next run of
        # that verb, once: the box did the work, and the caller never reads
        # its exit status (output it could not decode, say).
        self.raise_after: dict[str, Exception] = {}
        # (host, run_id, slot) for each supervisor that started.
        self.started: list[tuple[str, str | None, int]] = []
        # (host, run_id, why) for each supervisor that would have waited.
        self.waited: list[tuple[str, str | None, str]] = []
        self.refused: list[tuple[str, str | None, str]] = []
        # Each refusal of the contract, in order: what reached the box
        # that only the whole slot script may.
        self.violations: list[str] = []
        self._held = contextlib.ExitStack()
        # (host, run_id) -> what holds that supervisor's slot, until it ends.
        self._running: dict[tuple[str, str | None], contextlib.ExitStack] = {}
        _MADE.append(self)
        # One script at a time: redirect_stdout swaps the process's stdout.
        self._one_at_a_time = threading.Lock()

    def dir(self, host: str) -> str:
        """The box `host`'s run root: provisioned the way its cloud-init
        leaves it, `.slots` and, when `caps` names it, `.slots/.cap`."""
        path = self.root / "boxes" / host
        if not path.exists():
            (path / slots.SLOTS_DIR).mkdir(parents=True)
            cap = self.caps.get(host, self.default_cap)
            if cap is not None:
                (path / slots.SLOTS_DIR / slots.CAP_NAME).write_text(f"{cap}\n")
        return str(path)

    def run_slot_script(self, args, *, host, timeout):
        return self.run_remote(
            "python3 - " + shlex.join(args),
            input=Path(slots.__file__).read_text(),
            pin_docker=False,
            check=False,
            host=host,
            timeout=timeout,
        )

    def run_remote(
        self,
        cmd: str,
        *,
        input=None,  # noqa: A002 -- run_remote's own keyword
        check=True,
        text=True,
        pin_docker=True,
        timeout=None,
        stream=False,
        host=None,
    ):
        argv = shlex.split(cmd)
        if argv[:2] != ["python3", "-"]:
            self._refuse(f"only the slot script reaches a fleet test's box, not {cmd!r}")
        if input != SLOTS_SOURCE:
            self._refuse(f"the box runs the script cassini/slots.py is, piped in whole, not with {cmd!r}")
        if host is None:
            self._refuse(
                f"the slot script names its machine (host=), never REMOTE_TEST_HOST's "
                f"{runtime.host()!r}: {cmd!r} was sent with none"
            )
        args = argv[2:]
        with self._one_at_a_time:
            self.calls.append((host, args))
            self.environ.append(dict(os.environ))
            if host in self.broken:
                return self.broken[host]
            refused = self.cannot_connect.pop(args[0], None) if args else None
            if refused is not None:
                return subprocess.CompletedProcess(argv, 255, "", refused)
            box = self.dir(host)
            action = self.before.pop(args[0], None) if args else None
            if action is not None:
                action(host)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = slots.main([box if a == self.base else a for a in args], now=self.now)
            lost = self.answer_lost.pop(args[0], None) if args else None
            raised = self.raise_after.pop(args[0], None) if args else None
        if raised is not None:
            raise raised
        if lost is not None:
            return subprocess.CompletedProcess(argv, 255, "", lost)
        return subprocess.CompletedProcess(argv, code, out.getvalue(), "")

    def reservations(self, host: str) -> dict[int, str]:
        """Each reserved slot on `host` and the run id its reservation names."""
        box = self.dir(host)
        found = {}
        for index in range(lifecycle.DEFAULT_MAX_PARALLEL):
            held = slots.read_reservation(box, index)
            if held is not None:
                found[index] = held.run_id
        return found

    def start_supervisor(
        self, host: str, run_id: str | None, machine_max_runs: int | None = None, kind: str | None = None
    ) -> None:
        """What a supervisor launched for `run_id` on `host` does first:
        provision, then acquire its slot without waiting, and hold it. A
        run id `cassini run` reserved a slot for is the one its
        supervisor adopts. `machine_max_runs` is the limit the launch
        carried to it (cassini-2i57.22): a run placed on the fleet takes
        its slot against its machine's own limit, a run nobody placed
        against the box's cap. `kind` (labels.Kind's value) is what this
        branch's supervisor records beside its run id for the slot it
        holds (cassini-2i57.25); None records nothing, as main's does."""
        box = self.dir(host)
        slots.provision(box, count=lifecycle.DEFAULT_MAX_PARALLEL)
        adopt = {"reservation": run_id} if run_id is not None else {}
        limit = {"limit": machine_max_runs} if machine_max_runs is not None else {}
        named = {"kind": kind} if kind is not None else {}
        run = contextlib.ExitStack()
        try:
            slot = run.enter_context(
                slots.acquire(
                    box,
                    count=lifecycle.DEFAULT_MAX_PARALLEL,
                    wait=False,
                    # The box's clock, as the script's. On this machine's
                    # own clock every reservation the boxes took (at
                    # `now`, a fixed date) reads as expired: ahead of it,
                    # as a clock set back, or long past.
                    now=lambda: self.now,
                    **adopt,
                    **limit,
                    **named,
                )
            )
        except slots.SlotsBusy as exc:
            target = self.waited if machine_max_runs is None else self.refused
            target.append((host, run_id, str(exc)))
            return
        self._held.enter_context(run)
        self._running[(host, run_id)] = run
        self.started.append((host, run_id, slot))

    def end_supervisor(self, host: str, run_id: str | None) -> None:
        """The supervisor of `run_id` on `host` ends, as a finished run's
        does: its holder record goes, and its slot's lock with it."""
        self._running.pop((host, run_id)).close()

    def hold_like_old_supervisor(self, host: str, slot: int = 0) -> None:
        """What a supervisor whose slots.py predates the fence does on
        `host`: flock slot `slot`'s file directly, with no admission lock and
        no look at the box's fence, and hold it until the test ends
        (cassini-2i57.9). A box runs one when a launch built its image from a
        source cache that could not refresh (srccache.py, cassini-2i57.68)."""
        box = self.dir(host)
        slots.provision(box, count=lifecycle.DEFAULT_MAX_PARALLEL)
        fd = os.open(os.path.join(box, slots.SLOTS_DIR, f"{slots.SLOT_PREFIX}{slot}"), os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self._held.callback(os.close, fd)
        self.started.append((host, None, slot))

    def fence(self, host: str) -> slots.Fence | None:
        """The fence on `host`'s box, as the box's own file holds it."""
        return slots.read_fence(self.dir(host))

    def close(self) -> None:
        self._held.close()

    def _refuse(self, why: str) -> None:
        """Record `why` and raise it, for the code under test to see."""
        self.violations.append(why)
        raise AssertionError(why)


@contextlib.contextmanager
def contract_kept() -> Iterator[None]:
    """Close every FakeBoxes made inside, then fail if any refused what
    reached it, whether or not the code under test caught the refusal."""
    start = len(_MADE)
    try:
        yield
    finally:
        made = _MADE[start:]
        del _MADE[start:]
        for boxes in made:
            boxes.close()
    refused = [why for boxes in made for why in boxes.violations]
    if refused:
        pytest.fail(
            "a fleet test's box was sent what only the whole slot script may be:\n  " + "\n  ".join(refused),
            pytrace=False,
        )
