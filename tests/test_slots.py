"""The run-slot semaphore. The lock was never the problem.

`flock` is exactly right for this: the kernel releases it when the holder dies,
which is the crash-recovery story you want and which no queue daemon or lock
service would improve on. §6 of the design doc says keep it.

What was wrong is everything built around it. The bash acquires a slot with

    exec {sfd}>"$_base/.slots/sa-slot-$i"

and `>` creates the file if it is missing. So the slot file is created at
RUNTIME by whichever identity happens to arrive first — and a root-context run
creating `sa-slot-0` as root permanently EACCES-blocks every other identity
from that slot forever. As the comment in the wrapper puts it: flock is
advisory, but `open()`+`O_TRUNC` is not.

So the fix is not a better lock. It is making the runtime path unable to create
a slot file at all: provision them once with correct ownership, and open
without `O_CREAT` thereafter. A missing slot then fails loudly with "run
provision" instead of silently creating a landmine.
"""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cassini import slots
from cassini.slots import (
    SlotsBusy,
    SlotsNotProvisioned,
    SlotsPermissionDenied,
    acquire,
    orchestrator_lock_base,
    provision,
    recorded_cap,
    set_cap,
    slot_paths,
    wid_lock,
)
from tests.package_scan import PKG, modules, plant, rel

PKG_ROOT = Path(__file__).resolve().parent.parent


class TestProvisioning:
    def test_slot_files_and_directory_are_world_writable(self, tmp_path):
        """cassini-qwv9: restores the shared-access the mechanism used to
        guard, deleted when the module assumed a box has exactly one identity
        -- and WORLD-writable, not merely group-writable, which measurably
        does not work under rootless Docker. A second real identity's own
        container namespace maps only ITS OWN invoking uid; a slot file
        owned by a different real identity (even one sharing a host Unix
        group with it) is outside that mapping and appears as the kernel's
        overflow id (65534, "nobody") from inside the container -- confirmed
        live: group-writable 0o664 under a group-writable+setgid .slots dir
        still PermissionError'd for a second identity, because the container
        cannot evaluate group membership for an id it does not know exists.
        "Other" is the only permission class an unmapped identity is ever
        evaluated against, so it is the only one that actually crosses
        identities here -- the same EACCES-forever shape this module's own
        docstring already names for the pre-fix bash version, just with a
        different first-writer."""
        provision(str(tmp_path), count=2)
        dir_mode = (tmp_path / ".slots").stat().st_mode
        assert dir_mode & 0o002, f".slots is not world-writable: {oct(dir_mode)}"
        for path in slot_paths(str(tmp_path), 2):
            file_mode = os.stat(path).st_mode
            assert file_mode & 0o002, f"{path} is not world-writable: {oct(file_mode)}"

    def test_it_creates_exactly_the_requested_slots(self, tmp_path):
        provision(str(tmp_path), count=2)
        names = sorted(p.name for p in (tmp_path / ".slots").iterdir() if p.name.startswith("sa-slot-"))
        assert names == ["sa-slot-0", "sa-slot-1"]

    def test_it_is_idempotent_and_does_not_truncate(self, tmp_path):
        """Re-provisioning must not disturb a slot someone is holding.
        Truncating a locked slot file is how the original bug destroyed state
        underneath a live run."""
        provision(str(tmp_path), count=1)
        (tmp_path / ".slots" / "sa-slot-0").write_text("held")
        provision(str(tmp_path), count=1)
        assert (tmp_path / ".slots" / "sa-slot-0").read_text() == "held"


class TestAcquisitionCannotCreateASlot:
    def test_acquiring_without_provisioning_raises(self, tmp_path):
        """The bug, inverted. The old path would CREATE sa-slot-0 here, owned
        by whoever ran first, locking everyone else out permanently. Failing
        loudly is the entire fix."""
        with pytest.raises(SlotsNotProvisioned):
            with acquire(str(tmp_path), count=2):
                pass

    def test_no_slot_file_is_created_by_a_failed_acquisition(self, tmp_path):
        with pytest.raises(SlotsNotProvisioned):
            with acquire(str(tmp_path), count=2):
                pass
        assert not (tmp_path / ".slots").exists() or list((tmp_path / ".slots").iterdir()) == []


class TestMutualExclusion:
    def test_a_slot_is_held_exclusively(self, tmp_path):
        provision(str(tmp_path), count=1)
        with acquire(str(tmp_path), count=1) as first:
            assert first == 0
            with pytest.raises(TimeoutError):
                with acquire(str(tmp_path), count=1, wait=False):
                    pass

    def test_a_second_run_takes_the_second_slot(self, tmp_path):
        provision(str(tmp_path), count=2)
        with acquire(str(tmp_path), count=2) as a:
            with acquire(str(tmp_path), count=2) as b:
                assert {a, b} == {0, 1}

    def test_releasing_frees_the_slot_for_the_next_run(self, tmp_path):
        provision(str(tmp_path), count=1)
        with acquire(str(tmp_path), count=1) as first:
            assert first == 0
        with acquire(str(tmp_path), count=1) as again:
            assert again == 0

    def test_the_kernel_releases_the_lock_when_the_holder_dies(self, tmp_path):
        """Why flock is kept rather than replaced.

        No queue daemon, no lock service, no heartbeat: the fd closes when the
        process dies and the slot is free — including after SIGKILL, where no
        cleanup code of ours runs at all. That is the same crash path on which
        `trap cleanup EXIT` fails, and it is why §6 says keep the primitive.

        Driven with a real subprocess rather than multiprocessing: a forked
        child sharing pytest's state deadlocks, and the point here is a genuine
        separate process being killed outright.
        """
        provision(str(tmp_path), count=1)
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys, time\n"
                "from cassini.slots import acquire\n"
                f"with acquire({str(tmp_path)!r}, count=1):\n"
                "    print('held', flush=True)\n"
                "    time.sleep(60)\n",
            ],
            stdout=subprocess.PIPE,
            text=True,
            cwd=str(PKG_ROOT),
        )
        try:
            assert holder.stdout is not None
            assert holder.stdout.readline().strip() == "held"

            with pytest.raises(TimeoutError):
                with acquire(str(tmp_path), count=1, wait=False):
                    pass

            holder.kill()  # SIGKILL — the holder runs no cleanup whatsoever
            holder.wait(timeout=10)

            with acquire(str(tmp_path), count=1, wait=False) as reclaimed:
                assert reclaimed == 0
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait(timeout=5)


class TestPermissionDenialIsNotOrdinaryBusy:
    """The `except OSError: continue` this module used to have around
    `os.open()` treated a permanent EACCES exactly like a slot someone else
    merely holds right now — both just meant "try the next one, then wait".
    For a slot this identity can never open, "wait" is a lie: no amount of
    time changes who owns the file. This is the exact scenario the module's
    own docstring names: a root-owned slot file permanently blocking every
    other identity.
    """

    def test_every_slot_denied_raises_immediately_even_when_wait_is_true(self, tmp_path):
        """The bug, made concrete: `wait=True` (acquire()'s own default) must
        not loop forever narrating a wait that can never end."""
        provision(str(tmp_path), count=2)
        for path in slot_paths(str(tmp_path), 2):
            os.chmod(path, 0o000)
        try:
            started = time.monotonic()
            with pytest.raises(SlotsPermissionDenied):
                with acquire(str(tmp_path), count=2, wait=True, poll=5.0):
                    pass
            # Raised on the FIRST pass, not after sleeping through a poll
            # cycle -- proof this did not fall into the ordinary wait loop.
            assert time.monotonic() - started < 2.0
        finally:
            for path in slot_paths(str(tmp_path), 2):
                os.chmod(path, 0o644)

    def test_every_slot_denied_raises_even_with_wait_false(self, tmp_path):
        provision(str(tmp_path), count=1)
        os.chmod(slot_paths(str(tmp_path), 1)[0], 0o000)
        try:
            with pytest.raises(SlotsPermissionDenied):
                with acquire(str(tmp_path), count=1, wait=False):
                    pass
        finally:
            os.chmod(slot_paths(str(tmp_path), 1)[0], 0o644)

    def test_one_denied_slot_beside_a_usable_one_still_acquires(self, tmp_path):
        """Only fatal when EVERY slot is denied. A box with one mis-owned slot
        file beside an ordinary usable one must still work through the one
        that is fine -- this is what makes waiting worthwhile at all."""
        provision(str(tmp_path), count=2)
        denied = slot_paths(str(tmp_path), 2)[0]
        os.chmod(denied, 0o000)
        try:
            with acquire(str(tmp_path), count=2, wait=False) as slot:
                assert slot == 1
        finally:
            os.chmod(denied, 0o644)

    def test_one_denied_slot_beside_a_held_one_reports_busy_not_permission_denied(self, tmp_path):
        """Mixed case: slot 0 is permanently denied, slot 1 is merely held by
        someone else right now. That is still ordinary contention -- SlotsBusy,
        not SlotsPermissionDenied -- because slot 1 really might free up."""
        provision(str(tmp_path), count=2)
        denied = slot_paths(str(tmp_path), 2)[0]
        os.chmod(denied, 0o000)
        try:
            with acquire(str(tmp_path), count=2):
                with pytest.raises(SlotsBusy):
                    with acquire(str(tmp_path), count=2, wait=False):
                        pass
        finally:
            os.chmod(denied, 0o644)

    def test_slots_busy_is_still_a_timeout_error(self, tmp_path):
        """Existing callers written before SlotsBusy existed catch
        TimeoutError; that must keep working unchanged."""
        provision(str(tmp_path), count=1)
        with acquire(str(tmp_path), count=1):
            with pytest.raises(TimeoutError):
                with acquire(str(tmp_path), count=1, wait=False):
                    pass


class TestPaths:
    def test_slot_paths_are_stable_and_predictable(self, tmp_path):
        assert [os.path.basename(p) for p in slot_paths(str(tmp_path), 3)] == [
            "sa-slot-0",
            "sa-slot-1",
            "sa-slot-2",
        ]


class TestWaitingIsNarrated:
    """A queued run must SAY it is queued.

    Observed live: a supervisor container up 20 minutes with completely empty
    `docker logs`. It was healthy — waiting behind two runs holding slots 0 and
    1 — but nothing it emitted said so, and a silent container reads as hung.
    The bash path it replaces prints "[box] all 2 run-slots busy — queued" every
    5s, so this was a regression in exactly the area the epic is meant to
    improve: State.Running says true while the run produces no evidence of
    progress, which is the unanswerable-liveness problem in a new costume.
    """

    def test_the_wait_is_reported_while_queued(self, tmp_path):
        import threading

        provision(str(tmp_path), count=1)
        seen = []
        stop = threading.Event()

        def queued():
            # Blocks until the holder below releases, narrating each cycle.
            with acquire(str(tmp_path), count=1, poll=0.01, on_wait=seen.append):
                stop.set()

        with acquire(str(tmp_path), count=1):
            t = threading.Thread(target=queued, daemon=True)
            t.start()
            for _ in range(200):
                if seen:
                    break
                time.sleep(0.01)
        stop.wait(timeout=2.0)
        t.join(timeout=2.0)
        assert seen, "queued silently — nothing reported the wait"
        assert all(isinstance(w, float) for w in seen), f"expected elapsed seconds, got {seen!r}"

    def test_an_immediate_acquisition_reports_nothing(self, tmp_path):
        """No noise when there was no wait. A message on every acquisition
        trains the reader to ignore it, which defeats the purpose."""
        provision(str(tmp_path), count=1)
        seen = []
        with acquire(str(tmp_path), count=1, on_wait=seen.append) as slot:
            assert slot == 0
        assert seen == [], f"reported a wait that did not happen: {seen!r}"

    def test_it_works_without_a_callback(self, tmp_path):
        """The callback is optional; slots.py must not require a logger."""
        provision(str(tmp_path), count=1)
        with acquire(str(tmp_path), count=1) as slot:
            assert slot == 0


class TestTheBoxOwnsTheCap:
    """The slot count is a property of the BOX, not of whoever launches a run.

    It was read per-run from REMOTE_TEST_MAX, so a run started with 6 would take
    slot 5 while a concurrent run defaulting to 2 considered only slots 0-1 and
    could not see that six runs were live. Both were 'reading the same env var',
    which sounds like agreement and is not: each baked in whatever its own shell
    happened to hold.

    Recording the cap next to the slots makes the semaphore self-describing, and
    lowering it a deliberate act on the box rather than a variable in a shell.
    """

    def test_provisioning_records_the_cap(self, tmp_path):
        provision(str(tmp_path), count=2)
        assert (tmp_path / ".slots" / ".cap").read_text().strip() == "2"

    def test_a_later_run_adopts_the_recorded_cap_over_its_own(self, tmp_path):
        """The disagreement, made harmless: the box said 2, so 2 it is."""
        provision(str(tmp_path), count=2)
        notes = []
        with acquire(str(tmp_path), count=6, on_conflict=notes.append) as first:
            assert first in (0, 1)
        assert notes, "adopted a different cap without saying so"
        assert "2" in notes[0] and "6" in notes[0], f"unhelpful message: {notes[0]!r}"

    def test_agreement_is_silent(self, tmp_path):
        provision(str(tmp_path), count=2)
        notes = []
        with acquire(str(tmp_path), count=2, on_conflict=notes.append):
            pass
        assert notes == [], f"reported a conflict that does not exist: {notes!r}"

    def test_a_higher_env_cannot_admit_more_runs_than_the_box_allows(self, tmp_path):
        """The actual over-admission this closes."""
        provision(str(tmp_path), count=1)
        with acquire(str(tmp_path), count=1):
            with pytest.raises(TimeoutError):
                # Claiming 6 must not conjure slots 1-5 into existence.
                with acquire(str(tmp_path), count=6, wait=False):
                    pass

    def test_slots_without_a_recorded_cap_still_work(self, tmp_path):
        """Every box provisioned before this existed. /srv/sa-runs currently has
        sa-slot-0..5 and no .cap file."""
        provision(str(tmp_path), count=2)
        (tmp_path / ".slots" / ".cap").unlink()
        with acquire(str(tmp_path), count=2) as slot:
            assert slot == 0

    def test_reprovisioning_does_not_silently_change_the_cap(self, tmp_path):
        """A second run with a different env must not rewrite box policy."""
        provision(str(tmp_path), count=2)
        provision(str(tmp_path), count=6)
        assert (tmp_path / ".slots" / ".cap").read_text().strip() == "2"


class TestTheCapCanBeChangedDeliberately:
    """A user raised REMOTE_TEST_MAX from 2 to 5 and nothing happened.

    provision() writes the cap first-writer-wins so a RUN cannot redefine the
    box's policy as a side effect. Correct — and it left no supported way to
    change it at all, so the .cap file written days earlier kept admitting 2
    while four slot files sat free and the box ran at 13% load.

    The failure was silent: the disagreement is reported through on_conflict,
    which the supervisor prints into its own logs — not where someone who edited
    a default would look.

    An explicit command is not what first-writer-wins guards against.
    """

    def test_setting_the_cap_changes_what_acquire_honours(self, tmp_path):
        provision(str(tmp_path), count=2)
        with acquire(str(tmp_path), count=2), acquire(str(tmp_path), count=2):
            with pytest.raises(TimeoutError):
                with acquire(str(tmp_path), count=2, wait=False):
                    pass

        set_cap(str(tmp_path), 4)
        # A third and fourth run now fit where the box previously admitted two.
        with acquire(str(tmp_path), count=4), acquire(str(tmp_path), count=4):
            with acquire(str(tmp_path), count=4, wait=False) as third:
                assert third == 2

    def test_it_returns_the_previous_value(self, tmp_path):
        """So the caller can SAY what changed. A cap that silently becomes a
        different number is how this bug happened in the first place."""
        provision(str(tmp_path), count=2)
        assert set_cap(str(tmp_path), 5) == 2

    def test_raising_the_cap_provisions_the_slots(self, tmp_path):
        """acquire() opens without O_CREAT on purpose, so a cap without slot
        files hands out a number the box cannot honour."""
        provision(str(tmp_path), count=2)
        set_cap(str(tmp_path), 5)
        names = sorted(p.name for p in (tmp_path / ".slots").iterdir() if p.name.startswith("sa-slot-"))
        assert len(names) == 5, names

    def test_a_run_still_cannot_redefine_the_cap(self, tmp_path):
        """The invariant this must not break: provision() remains
        first-writer-wins, so only the explicit command changes policy."""
        provision(str(tmp_path), count=2)
        provision(str(tmp_path), count=6)
        assert recorded_cap(str(tmp_path)) == 2


class TestOneDefinitionOfTheSlotCap:
    """`this run wants 2, the box was provisioned with 5` printed on every run.

    Four places held that number: the wrapper's REMOTE_TEST_MAX default (5), the
    wrapper's own header comment (4), cassini's start-run option (2) and
    lifecycle's function defaults (2). The first fix changed ONE of them and the
    warning kept printing, because `cassini test` goes through launch()'s own
    default rather than the CLI option — a second place holding the same number,
    found only by running it again.

    Harmless in itself: the supervisor obeys the box's .cap and says so. But a
    warning that fires on every healthy run is one nobody reads when it finally
    means something, and it was read past a dozen times today.
    """

    def test_the_defaults_all_come_from_one_constant(self):
        import inspect

        from cassini import launch, lifecycle, supervisor

        for fn in (launch.launch, launch.start_run, supervisor.run):
            sig = inspect.signature(fn)
            assert sig.parameters["max_parallel"].default == lifecycle.DEFAULT_MAX_PARALLEL, (
                f"{fn.__qualname__} carries its own slot-cap default"
            )

    @staticmethod
    def _spelled_out(root: Path = PKG) -> list[str]:
        offenders = []
        for mod in modules(root):
            for i, line in enumerate(mod.read_text().splitlines(), 1):
                code = line.split("#", 1)[0]
                if "max_parallel" in code and "= 2" in code:
                    offenders.append(f"{rel(mod, root)}:{i}")
        return offenders

    def test_no_module_spells_the_number_out(self):
        """A literal is how the four copies happened. Only the constant's own
        definition may name it."""
        offenders = self._spelled_out()
        assert not offenders, f"{offenders} hardcode a slot-cap default"

    def test_a_number_spelled_out_in_the_fleet_is_caught(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2), and names a fleet
        module by its path inside the package."""
        root = plant(tmp_path, {"fleet/service.py": "def place(max_parallel = 2):\n    pass\n"})

        assert self._spelled_out(root) == ["fleet/service.py:1"]

    def test_it_matches_what_the_box_is_provisioned_with(self):
        """5, set on the box in /srv/sa-runs/.slots/.cap. The launcher's number
        is only a REQUEST — the supervisor obeys the box — so the point is that
        a healthy run makes no noise."""
        from cassini import lifecycle

        assert lifecycle.DEFAULT_MAX_PARALLEL == 5


class TestWidLockActuallySerializes:
    """cassini-djs9/cassini-uhyn/cassini-m2js: a mutex is only a fix if it
    genuinely excludes a second holder. Real threads, real `fcntl.flock` —
    mutation-verified by neutering the lock below and confirming THIS test
    then fails, the same bar the original (reverted) djs9/uhyn fix's own
    regression tests set (see that commit's message).
    """

    def test_two_threads_never_hold_the_lock_at_once(self, tmp_path):
        import threading

        base = str(tmp_path)
        inside = 0
        max_seen = 0
        lock_guard = threading.Lock()

        def worker():
            nonlocal inside, max_seen
            with wid_lock(base, "sa-abc-run-launch"):
                with lock_guard:
                    inside += 1
                    max_seen = max(max_seen, inside)
                time.sleep(0.05)
                with lock_guard:
                    inside -= 1

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        assert max_seen == 1, f"two threads were inside the locked section at once: max_seen={max_seen}"

    def test_a_neutered_lock_lets_the_same_test_catch_the_regression(self, tmp_path):
        """Proves the test above is not vacuously green: replacing `wid_lock`
        with a no-op context manager makes the SAME assertion shape fail."""
        import contextlib
        import threading

        overlap_seen = False
        inside = 0
        lock_guard = threading.Lock()

        @contextlib.contextmanager
        def fake_no_lock():
            yield

        def worker():
            nonlocal inside, overlap_seen
            with fake_no_lock():
                with lock_guard:
                    inside += 1
                    if inside > 1:
                        overlap_seen = True
                time.sleep(0.05)
                with lock_guard:
                    inside -= 1

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        assert overlap_seen, (
            "the neutered (no-op) lock should have let threads overlap -- if it didn't, the test above proves nothing"
        )

    def test_a_different_key_under_the_same_base_does_not_block_the_first(self, tmp_path):
        """Two DIFFERENT wids/keys must run concurrently -- this is a mutex per
        KEY, not a second box-wide semaphore."""
        base = str(tmp_path)
        with wid_lock(base, "sa-one-run-launch"):
            # A different key acquires immediately -- would hang (and the test
            # would time out) if this were scoped to `base` alone.
            with wid_lock(base, "sa-two-run-launch"):
                pass

    def test_released_on_exit_so_a_second_sequential_use_does_not_hang(self, tmp_path):
        base = str(tmp_path)
        with wid_lock(base, "sa-abc-run-launch"):
            pass
        with wid_lock(base, "sa-abc-run-launch"):
            pass

    def test_released_even_when_the_body_raises(self, tmp_path):
        base = str(tmp_path)
        with pytest.raises(ValueError):
            with wid_lock(base, "sa-abc-run-launch"):
                raise ValueError("boom")
        with wid_lock(base, "sa-abc-run-launch"):
            pass


class TestOrchestratorLockBaseIsGenuinelyLocalNotABoxPath:
    """cassini-djs9's own postmortem, made unable to recur: `start_run()`
    executes on the ORCHESTRATING machine, and the one time it locked on
    `base` (`run_base()`, the BOX's own path) it crashed a real remote-
    orchestrated `cassini run` with `OSError [Errno 30] Read-only file
    system: '/srv'`. No test caught it because every test stubbed `base` as
    a writable `tmp_path` -- the REAL primitive was never combined with the
    REAL production call site's REAL argument. These tests use the literal
    production value instead.
    """

    def test_it_lives_under_xdg_cache_home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
        assert orchestrator_lock_base() == str(tmp_path / "cassini" / "orchestrator-locks")

    def test_it_falls_back_to_the_home_cache_dir(self, monkeypatch):
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
        base = orchestrator_lock_base()
        assert base.endswith(os.path.join(".cache", "cassini", "orchestrator-locks"))

    def test_wid_lock_survives_the_real_production_base_value_being_unwritable(self, tmp_path, monkeypatch):
        """THE end-to-end regression test for cassini-djs9. `run_base()`'s
        real, production default is `/srv/sa-runs` -- a path this test
        machine does not have and cannot write to, exactly the shape of the
        machine that crashed. `orchestrator_lock_base()`, resolved against a
        real (tmp_path-redirected) XDG_CACHE_HOME, must be usable with
        `wid_lock()` regardless -- proving the fix never touches `base` at
        all, rather than merely mocking the crash away.
        """
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
        production_base = "/srv/sa-runs"  # cassini.model.RUN_ROOT's real, literal default
        assert not os.path.isdir(production_base) or not os.access(production_base, os.W_OK), (
            "this test's whole point requires production_base to be unwritable here -- "
            "if this fails, the test environment itself has a real, writable /srv/sa-runs"
        )
        # Never raises, and never touches `production_base` at all.
        with wid_lock(orchestrator_lock_base(), "sa-realcrash-run-launch"):
            pass
        assert os.path.isdir(os.path.join(str(tmp_path), "cassini", "orchestrator-locks")), (
            "wid_lock() did not actually create its lock directory under the resolved local base"
        )


# --- One admission for every way a run slot is taken (cassini-2i57.3) --------
#
# A slot was judged free in two places: the reservation `cassini run` takes
# through the script (`take`) and the supervisor's own `acquire()`. The bug
# cassini-9rx5.43 fixed was exactly two such places disagreeing, so these
# hold both entries to one answer, through the surfaces the box runs: the
# script's own command line, `slots.main(["take", ...])`, which `cassini run`
# pipes to `python3 -`, and `slots.acquire(wait=False)`, which a supervisor
# calls. Every row runs on two boxes set up alike, one per entry.

# The box's clock in these tests, in seconds since the epoch.
NOW = 1_800_000_000.0


def _take(box, run_id: str, *, count: int = 1, limit: int = 1, now: float = NOW) -> tuple[int, slots.Reply]:
    """`take` as the box runs it: its exit status, and the one line it
    printed, read back the way `cassini run` reads it."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = slots.main(["take", str(box), run_id, str(count), str(limit), "--now", str(now)])
    lines = out.getvalue().splitlines()
    assert len(lines) == 1, f"take answers in one line, not {lines!r}"
    return code, slots.parse_reply(lines[0])


def _took(box, run_id: str, **kw) -> int | str:
    """What `take` gave `run_id`: the slot it reserved, or "busy"."""
    code, reply = _take(box, run_id, **kw)
    if code == slots.BUSY_EXIT:
        assert reply.refused, reply
        return "busy"
    assert code == 0 and reply.reserved is not None, (code, reply)
    assert reply.reserved.run_id == run_id and reply.reserved.taken_at == kw.get("now", NOW), reply
    return reply.reserved.slot


def _acquired(box, run_id: str, *, count: int = 1, now: float = NOW) -> int | str:
    """What a supervisor of `run_id` gets from `acquire()` without waiting:
    its slot, or "busy"."""
    try:
        with slots.acquire(str(box), count=count, wait=False, reservation=run_id, now=lambda: now) as slot:
            return slot
    except slots.SlotsBusy:
        return "busy"


def _free(box, held: contextlib.ExitStack) -> None:
    slots.provision(str(box), count=1)


def _held_by_a_supervisor(box, held: contextlib.ExitStack) -> None:
    slots.provision(str(box), count=1)
    held.enter_context(slots.acquire(str(box), count=1))


def _reserved_by_another_run(box, held: contextlib.ExitStack) -> None:
    assert _took(box, "other-run", now=NOW - 60) == 0


def _reserved_past_the_ttl(box, held: contextlib.ExitStack) -> None:
    assert _took(box, "other-run", now=NOW - slots.RESERVATION_TTL_S - 1) == 0


def _reserved_before_the_clock_was_set_back(box, held: contextlib.ExitStack) -> None:
    """Taken when the box's clock read more than a TTL ahead of now."""
    assert _took(box, "other-run", now=NOW + slots.RESERVATION_TTL_S + 60) == 0


def _reserved_by_this_run(box, held: contextlib.ExitStack) -> None:
    assert _took(box, "this-run", now=NOW - 60) == 0


def _reserved_by_this_run_beside_a_slot_freed_since(box, held: contextlib.ExitStack) -> None:
    """Two slots: another run reserved slot 0 and this run slot 1; then the
    other run handed slot 0 back. This run's own slot still comes first."""
    assert _took(box, "other-run", count=2, limit=2, now=NOW - 60) == 0
    assert _took(box, "this-run", count=2, limit=2, now=NOW - 30) == 1
    with contextlib.redirect_stdout(io.StringIO()):
        assert slots.main(["release", str(box), "other-run"]) == 0


def _cap_lowered_below_a_free_slot(box, held: contextlib.ExitStack) -> None:
    """Two slot files, slot 0 held; then the cap is lowered to 1, so slot 1,
    free, is past the box's cap."""
    slots.provision(str(box), count=2)
    held.enter_context(slots.acquire(str(box), count=2))
    slots.set_cap(str(box), 1)


OCCUPANCY = [
    pytest.param(_free, 1, 0, id="free"),
    pytest.param(_held_by_a_supervisor, 1, "busy", id="held by a supervisor"),
    pytest.param(_reserved_by_another_run, 1, "busy", id="reserved by another run, live"),
    pytest.param(_reserved_past_the_ttl, 1, 0, id="reserved by another run, expired"),
    pytest.param(_reserved_before_the_clock_was_set_back, 1, 0, id="reserved, box clock set back since"),
    pytest.param(_reserved_by_this_run, 1, 0, id="reserved by this run"),
    pytest.param(_reserved_by_this_run_beside_a_slot_freed_since, 2, 1, id="reserved by this run, a lower slot free"),
    pytest.param(_cap_lowered_below_a_free_slot, 2, "busy", id="cap lowered"),
]


class TestOneAdmissionForBothEntries:
    @pytest.mark.parametrize(("setup", "count", "answer"), OCCUPANCY)
    def test_take_and_acquire_give_the_same_answer(self, tmp_path, setup, count, answer):
        with contextlib.ExitStack() as held:
            for entry in ("take", "acquire"):
                setup(tmp_path / entry, held)
            took = _took(tmp_path / "take", "this-run", count=count, limit=count)
            acquired = _acquired(tmp_path / "acquire", "this-run", count=count)

        assert (took, acquired) == (answer, answer)


class TestTheMachinesLimitIsAHardStop:
    """The owner (2026-11-23): the number of slots is a hard stop, and every
    machine runs one full run at a time. A box's `.cap` (5 on worker-a-vm)
    says how many slot files it has; the machine `cassini run` placed the
    run on says how many runs it takes (its max_runs, a pool's
    runs_per_server), and a reservation is admitted against that."""

    def test_a_second_reservation_on_a_one_run_machine_is_refused_whatever_the_cap(self, tmp_path):
        box = tmp_path / "box"
        slots.provision(str(box), count=5)
        assert _took(box, "first-run", count=5, limit=1) == 0

        code, reply = _take(box, "second-run", count=5, limit=1)

        assert code == slots.BUSY_EXIT, reply
        assert "slot 0: reserved by run first-run" in reply.refused, reply.refused
        assert slots.read_reservation(str(box), 1) is None

    def test_a_machine_that_takes_two_runs_admits_the_second_beside_the_first(self, tmp_path):
        box = tmp_path / "box"
        slots.provision(str(box), count=5)
        assert _took(box, "first-run", count=5, limit=2) == 0
        assert _took(box, "second-run", count=5, limit=2) == 1
        assert _took(box, "third-run", count=5, limit=2) == "busy"

    def test_a_slot_a_supervisor_holds_counts_against_the_limit_like_a_reserved_one(self, tmp_path):
        """A pinned run's supervisor holds slot 0 with no reservation: the
        machine already runs its one run."""
        box = tmp_path / "box"
        slots.provision(str(box), count=5)
        with slots.acquire(str(box), count=5):
            code, reply = _take(box, "placed-run", count=5, limit=1)

        assert code == slots.BUSY_EXIT and "slot 0: in use by a run" in reply.refused, reply

    def test_a_box_with_fewer_slots_than_the_machines_limit_refuses_once_they_are_taken(self, tmp_path):
        box = tmp_path / "box"
        slots.provision(str(box), count=1)
        assert _took(box, "first-run", count=1, limit=2) == 0
        assert _took(box, "second-run", count=1, limit=2) == "busy"


def _takers(box, run_ids: tuple[str, ...], *, count: int, limit: int, go) -> list[subprocess.Popen]:
    """One `take` process per run id against `box`, each started and then
    held until `go` exists, so all of them take at the same instant. Each
    runs cassini/slots.py as `__main__` in an isolated interpreter (`-I`),
    as a box with no cassini installed runs the script `cassini run` sends."""
    start = (
        "import os, runpy, sys, time\n"
        "go, script = sys.argv[1], sys.argv[2]\n"
        "sys.argv = sys.argv[2:]\n"
        "while not os.path.exists(go):\n"
        "    time.sleep(0.001)\n"
        "runpy.run_path(script, run_name='__main__')\n"
    )
    return [
        subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-c",
                start,
                str(go),
                slots.__file__,
                "take",
                str(box),
                run_id,
                str(count),
                str(limit),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for run_id in run_ids
    ]


class TestTwoTakesAtOnce:
    """The atomicity the reservation rests on, exercised: two `take`
    processes in the box at the same instant (TQ-07a), not one after the
    other inside a faked sync."""

    @pytest.mark.parametrize(
        ("cap", "limit"),
        [pytest.param(1, 1, id="one free slot"), pytest.param(5, 1, id="five slots, a one-run machine")],
    )
    def test_one_wins_and_the_other_exits_busy(self, tmp_path, cap, limit):
        for round_ in range(8):
            box = tmp_path / f"box-{round_}"
            slots.provision(str(box), count=cap)
            go = tmp_path / f"go-{round_}"
            takers = _takers(box, ("run-a", "run-b"), count=cap, limit=limit, go=go)
            go.touch()
            answers = {}
            for run_id, taker in zip(("run-a", "run-b"), takers, strict=True):
                out, err = taker.communicate(timeout=60)
                answers[run_id] = (taker.returncode, slots.parse_reply(out) if out.strip() else err)

            codes = sorted(code for code, _ in answers.values())
            assert codes == [0, slots.BUSY_EXIT], f"round {round_}: {answers}"
            [winner] = [run_id for run_id, (code, _) in answers.items() if code == 0]
            [loser] = [run_id for run_id in answers if run_id != winner]
            reserved = answers[winner][1].reserved
            assert (reserved.slot, reserved.run_id) == (0, winner), answers
            # The loser decided after the winner's reservation was written,
            # never beside it: it names the reservation, not a momentary lock.
            assert f"slot 0: reserved by run {winner}" in answers[loser][1].refused, answers

    def test_a_take_decides_only_once_the_admission_in_progress_is_done(self, tmp_path):
        """The box's admission lock is a flock on `.slots` itself. Every take,
        release, reap and supervisor acquire made by this module's code
        (cassini-2i57.3 on) decides under it; code from before has no such
        lock. A launch can start such a supervisor: SUPERVISOR_IMAGE is
        built from the client's checkout of origin/main (srccache), and a
        cache that could not refresh keeps an older checkout
        (cassini-2i57.68), one whose slots.py has no admission lock and no
        reservation. That supervisor flocks the first slot file no other
        process flocks, without waiting for this lock or reading a
        reservation: it can take a slot another run reserved, and it leaves
        its own run's reservation to expire. It also ignores the machine
        limit the launch puts in its environment (cassini-2i57.22): the run
        starts, and the box's cap decides. Here another taker holds the lock
        in the middle of a decision; a take waits for it, then reserves."""
        box = tmp_path / "box"
        slots.provision(str(box), count=1)
        lock = os.open(box / ".slots", os.O_RDONLY)
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            taker = subprocess.Popen(
                [sys.executable, "-I", slots.__file__, "take", str(box), "run-a", "1", "1"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            with pytest.raises(subprocess.TimeoutExpired):
                taker.wait(timeout=1.0)
            assert slots.read_reservation(str(box), 0) is None, "a take decided while another admission held the lock"
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            os.close(lock)

        out, err = taker.communicate(timeout=60)
        assert taker.returncode == 0, err
        assert slots.parse_reply(out).reserved == slots.Reservation(
            0, "run-a", slots.read_reservation(str(box), 0).taken_at
        )


class TestAReservationThatCannotBeRemoved:
    def test_acquire_raises_and_leaves_the_slot_free_for_another_process(self, tmp_path):
        """PP-05: the supervisor adopts its run's reservation by removing the
        file, and a removal that raises must let go of the slot it holds,
        not leave it flocked until the process exits."""
        box = tmp_path / "box"
        assert _took(box, "my-run") == 0
        slots_dir = box / ".slots"
        slots_dir.chmod(0o555)  # its files stay as they are; none can be removed
        try:
            with pytest.raises(PermissionError):
                with slots.acquire(str(box), count=1, wait=False, reservation="my-run", now=lambda: NOW):
                    pass

            other = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import fcntl, os, sys\n"
                    "fd = os.open(sys.argv[1], os.O_RDWR)\n"
                    "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                    "print('held')\n",
                    slot_paths(str(box), 1)[0],
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
        finally:
            slots_dir.chmod(0o777)

        assert other.stdout.strip() == "held", other.stderr


class TestOneReplyLine:
    def test_every_verb_answers_one_json_line_that_reads_back(self, tmp_path):
        box = tmp_path / "box"
        code, reply = _take(box, "my-run", now=NOW)
        assert code == 0 and reply.reserved == slots.Reservation(slot=0, run_id="my-run", taken_at=NOW), reply

        for argv, field in (
            (["release", str(box), "my-run"], "released"),
            (["reap", str(box), "--now", str(NOW)], "reaped"),
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                assert slots.main(argv) == 0
            [line] = out.getvalue().splitlines()
            assert list(json.loads(line)) == [field], line
            answered = getattr(slots.parse_reply(line), field)
            assert answered == ((slots.Reservation(0, "my-run", NOW),) if field == "released" else ()), line

    def test_anything_else_is_not_a_reply(self):
        for out in ("", "leased 0", '{"reserved": 0}', '{"what": "else"}', "Traceback (most recent call last):"):
            with pytest.raises(ValueError):
                slots.parse_reply(out)
