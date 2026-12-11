"""`cassini run` reserves its run slot on the box before it syncs, so runs placed at once never queue (cassini-9rx5.43).

Found in the live burst test, 2026-11-23: one server with one free run slot,
and three `cassini run` calls started at once from three worktrees. Each
placement read that one free slot from its own snapshot, so all three were
placed on the server, synced, and launched, and the box's slot cap let one
run and queued the other two ("all 5 run-slots busy — queued Ns, waiting
for a free slot"). The owner's rule (bd memory
cassini-fleet-optimizes-for-fastest-execution): never queue a run behind
another; start a new server.

The box is the one place every placement can see, so the slot is taken
there: before it syncs, `cassini run` reserves the chosen slot on the
machine itself, atomically (cassini/slots.py, piped to `python3 -` over
`run_remote()`), and the run's supervisor adopts that reservation rather
than acquiring a slot anew. A reservation that cannot be taken counts the
machine full, and placement places again: another machine, or a server of
the run's own. A reservation whose run never starts expires after
slots.RESERVATION_TTL_S, so a client that died does not hold a slot. A
run pinned (REMOTE_TEST_HOST) to a machine the configuration names reserves
its slot there the same way, against that machine's own limit, and a box
that refuses it refuses the run (tests/test_fleet_pinned_runs.py,
cassini-2i57.59).

Every `cassini run` here drives the real CLI against a configuration file
and a `CASSINI_FLEET_FAKE` world (tests/test_fleet_burst.py's `burst`), and
each machine's slots live in a directory of their own
(tests/fleet_box.py's FakeBoxes), where the reservation script runs, and
where each launch starts what the run's supervisor starts with: its slot,
taken without waiting, and held as a live run holds it.

    three runs placed at once on one free slot?       one runs there; two get servers of their own; no box queues
    and another machine has a free slot?              the refused run goes there at once, creating nothing
    a server with two slots?                          a reservation holds one; the next run takes the other
    no time to wait (--fleet-wait 0)?                 the refused run launches nothing and says why
    the client died after reserving?                  the slot is held until the TTL, and free after it
    a pinned run?                                     tests/test_fleet_pinned_runs.py
    a box that cannot run the script?                 passed over; unknown admission never authorizes a launch
    a launch that fails after the reservation?        the reservation is handed back, to the machine that took it
    and when cassini runs on the workload host?       the same machine, over ssh, not a `bash -c` on its own box
    a run started on the workload host and placed     its sync and launch go there, over ssh, and its
      on another machine?                               supervisor there adopts the slot it reserved
    and one placed on the workload host itself, or    it syncs and launches where it is, locally
      pinned by its caller's own REMOTE_TEST_HOST?
    `cassini reap`?                                   the expired reservations of the box host() names; on a
                                                        fleet box's cron, the box it runs on
    the supervisor of a reserved run?                 runs in the reserved slot and takes no other
    worker-a-vm free, its .cap above max_runs?        it takes max_runs runs; the next gets a new server
    a placed run's reservation expired, or never      its supervisor refuses without queueing once its machine's
      taken, and another run holds a slot there?        own limit is taken; a pinned run is also refused
    how does that limit reach the supervisor?         in its container's environment, its argv unchanged
    which machine does the reservation reach?         the one placement chose, named, with REMOTE_TEST_HOST
                                                        unset and the environment the same through the wait
"""

from __future__ import annotations

import _thread
import fcntl
import itertools
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from cassini import boxslots, labels, lifecycle, main, model, runtime, slots, supervisor
from cassini import launch as launch_mod
from cassini import reap as reap_mod
from cassini import sync as sync_mod
from cassini.fleet import fake, placement
from tests import capabilities, test_fleet_burst, test_per_repo_facts
from tests.test_fleet_burst import EXAMPLE, FULL, _plain, _spot_pool, _spot_server
from tests.test_fleet_placement import IDLE, _busy, _FakeTime

# test_fleet_burst's fixture: a fleet, a fake world, and `cassini run`.
burst = test_fleet_burst.burst
# test_per_repo_facts's fixture: a real `docker` on PATH recording the argv
# a launch hands the daemon, the box-native transport, and the run root in
# the test's own directory.
box = test_per_repo_facts.box

SPOT_1 = "fleet-spot-1"


class _Worktrees:
    """`cassini run` in several worktrees, each as its own process.

    `during_sync[root]` runs while that worktree's run syncs: after its
    placement, before its launch, which is when another run's placement
    still reads the slot it was placed in as free. Each launch starts the
    run's supervisor on the box it went to and marks the machine busy in
    the world, as its run would be once live."""

    def __init__(self, burst) -> None:
        self.burst = burst
        self.root = ""
        # worktree root -> the host its run launched on, and with what.
        self.launched: dict[str, str] = {}
        self.launch_kw: dict[str, dict] = {}
        self.during_sync: dict[str, Callable[[], None]] = {}
        burst.monkeypatch.setattr(main.repo, "repo_root", lambda: self.root)
        burst.monkeypatch.setattr(sync_mod, "sync_tree", self._sync)
        burst.monkeypatch.setattr(main.launch_mod, "launch", self._launch)

    def _sync(self, *a, **k) -> None:
        hook = self.during_sync.pop(self.root, None)
        if hook is not None:
            hook()

    def _launch(self, observer, mutator, **kw):
        host = runtime.host()
        self.launched[self.root] = host
        self.launch_kw[self.root] = kw
        self.burst.boxes.start_supervisor(host, kw.get("run_id"), kw.get("machine_max_runs"))
        self.burst.update(lambda w: w["machines"].update({host: _busy(1)}))
        return SimpleNamespace(name="sa-sup", run_id=kw.get("run_id") or "r" * 32)

    def run_in(self, root: Path, *argv: str, env: dict[str, str] | None = None):
        """`cassini run` in the worktree at `root`, started with `env` and
        nothing pinned otherwise; the host it pins goes when it ends."""
        os.makedirs(root, exist_ok=True)
        before, self.root = self.root, str(root)
        names = (runtime.HOST_ENV, main.HOST_ORIGIN_ENV)
        outer = {k: os.environ.pop(k, None) for k in names}
        os.environ.update(env or {})
        cwd = os.getcwd()
        os.chdir(root)
        try:
            return self.burst.run(*argv)
        finally:
            os.chdir(cwd)
            self.root = before
            for key in names:
                os.environ.pop(key, None)
            os.environ.update({k: v for k, v in outer.items() if v is not None})


def _boot(burst) -> None:
    """Every server the provider created and nothing has read yet is
    reachable now, and idle."""
    burst.update(lambda w: [w["machines"].setdefault(f"fleet-{name}", IDLE) for name in burst.created()])


def _one_server_one_slot(burst) -> None:
    """worker-a-vm full, and spot-1, made by `cassini fleet up` (no claim),
    idle with its one run slot (runs_per_server 1, the cap its cloud-init
    wrote). Every server a run creates has one slot too."""
    burst.write(EXAMPLE + _spot_pool(max_servers=3), {**FULL, SPOT_1: IDLE}, [_spot_server("101", "spot-1")])
    burst.boxes.default_cap = 1


class TestRunsPlacedAtOnceNeverQueueOnABox:
    def test_three_runs_placed_at_once_on_one_free_slot_run_on_three_machines(self, burst, tmp_path):
        """b starts while a syncs, and c while b syncs: each placement reads
        the slot the run before it was placed in as free, as the three
        placements of the live burst all read spot-1's one slot."""
        _one_server_one_slot(burst)
        trees = _Worktrees(burst)
        a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
        results = {}
        trees.during_sync[str(a)] = lambda: results.update(b=trees.run_in(b))
        trees.during_sync[str(b)] = lambda: results.update(c=trees.run_in(c))
        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=lambda polls: _boot(burst)))

        results["a"] = trees.run_in(a)

        for tree, result in results.items():
            assert result.exit_code == 0, f"{tree}: {result.output}"
        made = burst.created()
        assert trees.launched[str(a)] == SPOT_1, trees.launched
        assert len(made) == 2, f"two runs should each have created a server: {made}"
        assert {trees.launched[str(b)], trees.launched[str(c)]} == {f"fleet-{name}" for name in made}, trees.launched
        assert burst.boxes.waited == [], f"a supervisor waited for a free slot: {burst.boxes.waited}"
        assert sorted(host for host, _, _ in burst.boxes.started) == sorted(trees.launched.values())
        for tree in (b, c):
            said = _plain(results[tree.name].output)
            assert re.search(r"spot-1 has no free run slot after all", said), said

    def test_a_run_refused_its_slot_takes_another_machine_with_room_at_once(self, burst, tmp_path):
        """Placed again from the same look: the next server with a free slot,
        not a new one, and no wait."""
        burst.write(
            EXAMPLE + _spot_pool(max_servers=3),
            {**FULL, SPOT_1: IDLE, "fleet-spot-2": IDLE},
            [_spot_server("101", "spot-1"), _spot_server("102", "spot-2")],
        )
        burst.boxes.default_cap = 1
        trees = _Worktrees(burst)
        a, b = tmp_path / "a", tmp_path / "b"
        results = {}
        trees.during_sync[str(a)] = lambda: results.update(b=trees.run_in(b))
        clock = _FakeTime()
        burst.monkeypatch.setattr(placement, "time", clock)

        results["a"] = trees.run_in(a)

        for tree, result in results.items():
            assert result.exit_code == 0, f"{tree}: {result.output}"
        assert trees.launched == {str(a): SPOT_1, str(b): "fleet-spot-2"}, trees.launched
        assert burst.created() == [] and clock.sleeps == []
        assert burst.boxes.waited == [], burst.boxes.waited
        assert "placed on spot-2" in _plain(results["b"].output), results["b"].output

    def test_a_reservation_holds_one_slot_so_a_two_slot_server_takes_the_next_run_beside_it(self, burst, tmp_path):
        burst.write(
            EXAMPLE + _spot_pool(max_servers=3, runs_per_server=2),
            {**FULL, SPOT_1: IDLE},
            [_spot_server("101", "spot-1")],
        )
        burst.boxes.default_cap = 2
        trees = _Worktrees(burst)
        a, b = tmp_path / "a", tmp_path / "b"
        results = {}
        trees.during_sync[str(a)] = lambda: results.update(b=trees.run_in(b))

        results["a"] = trees.run_in(a)

        for tree, result in results.items():
            assert result.exit_code == 0, f"{tree}: {result.output}"
        assert burst.created() == [], "a run bought a server beside a free slot"
        assert trees.launched == {str(a): SPOT_1, str(b): SPOT_1}, trees.launched
        assert burst.boxes.waited == [], burst.boxes.waited
        assert sorted(slot for _, _, slot in burst.boxes.started) == [0, 1]

    def test_with_no_time_to_wait_a_run_whose_only_slot_was_reserved_first_launches_nothing(self, burst, tmp_path):
        _one_server_one_slot(burst)
        trees = _Worktrees(burst)
        a, b = tmp_path / "a", tmp_path / "b"
        results = {}
        trees.during_sync[str(a)] = lambda: results.update(b=trees.run_in(b, "--fleet-wait", "0"))

        results["a"] = trees.run_in(a)

        assert results["a"].exit_code == 0, results["a"].output
        assert results["b"].exit_code == 2, results["b"].output
        assert burst.created() == []
        assert trees.launched == {str(a): SPOT_1}, trees.launched
        said = _plain(results["b"].output)
        assert "spot-1 has no free run slot after all" in said and "nothing was synced or launched" in said, said

    def test_each_supervisor_adopts_the_slot_its_run_reserved(self, burst, tmp_path):
        _one_server_one_slot(burst)
        trees = _Worktrees(burst)

        result = trees.run_in(tmp_path / "a")

        assert result.exit_code == 0, result.output
        kw = trees.launch_kw[str(tmp_path / "a")]
        [(host, run_id, slot)] = burst.boxes.started
        assert (host, run_id, slot) == (SPOT_1, kw["run_id"], 0)
        # Adopted: the reservation became the held slot, and is gone.
        assert burst.boxes.reservations(SPOT_1) == {}


def _example_free(burst, max_runs: int) -> None:
    """worker-a-vm idle and taking `max_runs` full runs at once, its box
    provisioned with five slot files (`.cap` 5, as the real one is), and an
    AWS pool behind it whose every server takes one run (runs_per_server 1,
    the cap its cloud-init writes)."""
    machine = f'\n[[machine]]\nname = "worker-a-vm"\nmax_runs = {max_runs}\n'
    burst.write(machine + _spot_pool(max_servers=3), {"worker-a-vm": IDLE})
    burst.boxes.caps["worker-a-vm"] = 5
    burst.boxes.default_cap = 1


class TestAReservationCountsThePlacedMachinesOwnLimit:
    """The owner (2026-11-23): the number of slots is a hard stop. worker-a-vm
    takes one full run at a time (max_runs 1) while its box has five slot
    files (`.cap` 5), so a run placed there while another one placed a moment
    before is still syncing must not reserve a second slot: the box refuses
    it, and the run gets a server of its own."""

    @pytest.mark.parametrize("max_runs", [1, 2])
    def test_runs_placed_at_once_fill_example_to_its_max_runs_and_the_next_gets_a_new_server(
        self, burst, tmp_path, max_runs
    ):
        _example_free(burst, max_runs)
        trees = _Worktrees(burst)
        roots = [tmp_path / f"run-{n}" for n in range(max_runs + 1)]
        results = {}
        # Each run starts while the one before it syncs: every placement
        # reads worker-a-vm idle, as runs started at once from several
        # worktrees all read it.
        for before, after in itertools.pairwise(roots):
            trees.during_sync[str(before)] = lambda after=after: results.update({after.name: trees.run_in(after)})
        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=lambda polls: _boot(burst)))

        results[roots[0].name] = trees.run_in(roots[0])

        for tree, result in results.items():
            assert result.exit_code == 0, f"{tree}: {result.output}"
        on_example = [root.name for root in roots if trees.launched[str(root)] == "worker-a-vm"]
        assert on_example == [root.name for root in roots[:max_runs]], trees.launched
        [made] = burst.created()
        assert trees.launched[str(roots[-1])] == f"fleet-{made}", trees.launched
        assert burst.boxes.waited == [], f"a supervisor waited for a free slot: {burst.boxes.waited}"
        said = _plain(results[roots[-1].name].output)
        assert "worker-a-vm has no free run slot after all" in said, said


def _pinned_hosts_have_memory(burst) -> None:
    """The memory a pinned run reads on its host itself, when nothing
    placed it (cassini-9rx5.19): a 196 GB box."""
    burst.monkeypatch.setattr(
        lifecycle.top,
        "host_stats",
        lambda: lifecycle.top.HostStats(
            cores=40, load1=1.0, load5=1.0, mem_total_gb=196.0, mem_used_gb=49.0, psi_cpu=None
        ),
    )


class TestAPlacedRunsSupervisorTakesItsSlotAgainstItsMachinesLimit:
    """cassini-2i57.22, from cassini-2i57.3's review: the reservation is
    admitted against the placed machine's own limit, and so must the slot
    its supervisor takes. Otherwise a placed run starts beside another run
    whenever its reservation did not hold up to its supervisor: it expired
    (or was reaped) before the supervisor started, or the reservation call
    failed and the run went ahead unreserved. worker-a-vm takes one run
    (max_runs 1) while its box has five slot files (`.cap` 5).

    The other run is one pinned there (REMOTE_TEST_HOST), which takes the
    slot first. Since cassini-2i57.59 it carries the machine's limit too
    (tests/test_fleet_pinned_runs.py), so the next run pinned there is
    refused rather than admitted up to the box's cap."""

    def test_a_placed_run_whose_reservation_expired_is_refused_when_another_run_holds_the_slot(self, burst, tmp_path):
        _example_free(burst, max_runs=1)
        _pinned_hosts_have_memory(burst)
        trees = _Worktrees(burst)
        a, pinned, pinned_2 = tmp_path / "a", tmp_path / "pinned", tmp_path / "pinned-2"
        results = {}

        def slow_sync() -> None:
            # The sync outlasts the reservation, and meanwhile a run pinned
            # to worker-a-vm starts there and takes a slot.
            burst.boxes.now += slots.RESERVATION_TTL_S + 1
            results["pinned"] = trees.run_in(pinned, env={runtime.HOST_ENV: "worker-a-vm"})

        trees.during_sync[str(a)] = slow_sync

        results["a"] = trees.run_in(a)

        for tree, result in results.items():
            assert result.exit_code == 0, f"{tree}: {result.output}"
        assert trees.launched == {str(pinned): "worker-a-vm", str(a): "worker-a-vm"}, trees.launched
        run_id, pinned_id = trees.launch_kw[str(a)]["run_id"], trees.launch_kw[str(pinned)]["run_id"]
        started = [("worker-a-vm", pinned_id, 0)]
        assert burst.boxes.started == started, f"a second run started there: {burst.boxes.started}"
        assert burst.boxes.waited == []
        [(host, waiter, why)] = burst.boxes.refused
        assert (host, waiter) == ("worker-a-vm", run_id), burst.boxes.refused
        assert "limit of 1 run" in why, why

        # A run pinned there now is refused, not admitted against the box's cap.
        result = trees.run_in(pinned_2, env={runtime.HOST_ENV: "worker-a-vm"})
        assert result.exit_code == 2, result.output
        assert str(pinned_2) not in trees.launched, trees.launched
        assert burst.boxes.started == started, burst.boxes.started

    def test_a_failed_reservation_is_placed_elsewhere_instead_of_queuing(self, burst, tmp_path):
        _example_free(burst, max_runs=1)
        burst.boxes.broken["worker-a-vm"] = subprocess.CompletedProcess(
            [], 127, "", "bash: line 1: python3: command not found\n"
        )
        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=lambda _: _boot(burst)))
        trees = _Worktrees(burst)
        result = trees.run_in(tmp_path / "a")
        assert result.exit_code == 0, result.output
        assert trees.launched[str(tmp_path / "a")] != "worker-a-vm"
        assert burst.boxes.waited == [] and burst.boxes.refused == []
        said = _plain(result.output)
        assert "admission is unknown" in said and "python3: command not found" in said


class TestAReservationWhoseRunNeverStartsExpires:
    def test_a_dead_clients_reservation_holds_until_the_ttl_and_no_longer(self, burst, tmp_path):
        _one_server_one_slot(burst)
        trees = _Worktrees(burst)

        class _Died(BaseException):
            """The client killed between its reservation and its launch."""

        def die() -> None:
            raise _Died

        trees.during_sync[str(tmp_path / "a")] = die
        # Killed hard: the hand-back never reaches the box, as with a killed
        # process or a lost connection, so only the TTL frees the slot.
        burst.monkeypatch.setattr(boxslots, "release", lambda base, run_id, *, host: None)
        with pytest.raises(_Died):
            trees.run_in(tmp_path / "a")
        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=lambda polls: _boot(burst)))

        # A minute later the slot is still the dead run's: b makes its own.
        burst.boxes.now += 60
        b = trees.run_in(tmp_path / "b")
        assert b.exit_code == 0, b.output
        [made] = burst.created()
        assert trees.launched[str(tmp_path / "b")] == f"fleet-{made}", trees.launched

        # Past the TTL the slot is free again: c takes it, creating nothing.
        burst.boxes.now += slots.RESERVATION_TTL_S
        c = trees.run_in(tmp_path / "c")
        assert c.exit_code == 0, c.output
        assert trees.launched[str(tmp_path / "c")] == SPOT_1, trees.launched
        assert burst.created() == [made]
        assert burst.boxes.waited == [], burst.boxes.waited


class TestAnInterruptedRunHandsItsSlotBack:
    def test_ctrl_c_during_the_sync_hands_the_slot_back_at_once(self, burst, tmp_path):
        """From the review of cassini-9rx5.43: a run stopped before its launch
        (Ctrl-C, a failed rsync, any exception) hands back its reservation, so
        the next run takes the slot instead of buying a server."""
        _one_server_one_slot(burst)
        trees = _Worktrees(burst)

        def interrupted() -> None:
            raise KeyboardInterrupt

        trees.during_sync[str(tmp_path / "a")] = interrupted
        a = trees.run_in(tmp_path / "a")
        assert a.exit_code != 0 and str(tmp_path / "a") not in trees.launched, a.output
        assert burst.boxes.reservations(SPOT_1) == {}

        b = trees.run_in(tmp_path / "b")
        assert b.exit_code == 0, b.output
        assert trees.launched[str(tmp_path / "b")] == SPOT_1, trees.launched
        assert burst.created() == []


def _once(burst, target, name: str, replacement) -> None:
    """`target.name` is `replacement` for its next call, then itself again
    (`replacement(original, *args, **kwargs)`)."""
    original = getattr(target, name)
    calls = []

    def first(*a, **k):
        if not calls:
            calls.append(1)
            return replacement(original, *a, **k)
        return original(*a, **k)

    burst.monkeypatch.setattr(target, name, first)


def _ctrl_c_while_stamping(burst, trees) -> None:
    """Ctrl-C while the look's stamping holds the run up: the first label
    write signals the main thread, which is then waiting for the stamps
    (the review's N-02: nothing covered that wait)."""

    def interrupts(original, *a, **k):
        _thread.interrupt_main()
        return original(*a, **k)

    _once(burst, fake.FakeProvider, "set_labels", interrupts)


def _live_check_raises(burst, trees) -> None:
    def raises(original, *a, **k):
        raise RuntimeError("the daemon answered the poll with garbage")

    _once(burst, main.state, "is_live", raises)


def _ctrl_c_before_the_sync(burst, trees) -> None:
    """Ctrl-C between placement and the sync: here in the live check, which
    runs first after placement, and which its `except Exception` did not catch."""

    def interrupted(original, *a, **k):
        raise KeyboardInterrupt

    _once(burst, main.state, "is_live", interrupted)


def _sync_fails(burst, trees) -> None:
    def refused() -> None:
        raise lifecycle.DaemonRefused("the box's daemon refused the sync")

    trees.during_sync[trees.root] = refused


def _image_will_not_build(burst, trees) -> None:
    def stale(original, *a, **k):
        raise RuntimeError("sa-supervisor is stale and Dockerfile.supervisor is not available to rebuild it")

    _once(burst, main.launch_mod, "launch", stale)


def _launch_refused(burst, trees) -> None:
    def refused(original, *a, **k):
        raise sync_mod.RemoteNotReady("the box is not ready: /srv/sa-runs is not writable")

    _once(burst, main.launch_mod, "launch", refused)


def _launched_onto_another_run(burst, trees) -> None:
    """start_run's same-worktree race: another launch of this worktree came
    up first, and this launch attached to it, so this run's reservation is
    never adopted."""

    def theirs(original, *a, **k):
        return SimpleNamespace(name="sa-sup-theirs", run_id="t" * 32)

    _once(burst, main.launch_mod, "launch", theirs)


def _answer_lost_then_placement_refused(burst, trees) -> None:
    """The box took the slot but its answer was lost on the way back.
    Placement refuses rather than launching unreserved, and returns the
    uncertain reservation by its exact run id before the next retry."""
    burst.boxes.answer_lost["take"] = "Connection to fleet-spot-1 closed by remote host."
    burst.monkeypatch.setattr(placement, "DEFAULT_WAIT_S", 0.0)


class TestEveryWayARunEndsShortOfItsLaunchHandsItsSlotBack:
    """The review's N-02 (remediation plan WS9b, cassini-2i57.11): for each way
    `cassini run` ends after placement and before its own launch, spot-1's box
    holds no reservation for it afterwards, and the next run takes that slot
    rather than buying a server it did not need. The first and the third
    leaked: nothing covered the stamping wait, and Ctrl-C is not an
    Exception."""

    @pytest.mark.parametrize(
        "ends",
        [
            _ctrl_c_while_stamping,
            _live_check_raises,
            _ctrl_c_before_the_sync,
            _sync_fails,
            _image_will_not_build,
            _launch_refused,
            _launched_onto_another_run,
            _answer_lost_then_placement_refused,
        ],
        ids=lambda ends: ends.__name__.lstrip("_"),
    )
    def test_the_box_holds_no_reservation_for_it(self, burst, tmp_path, ends):
        _one_server_one_slot(burst)
        trees = _Worktrees(burst)
        a, b = tmp_path / "a", tmp_path / "b"
        os.makedirs(a)
        trees.root = str(a)
        ends(burst, trees)
        trees.root = ""

        try:
            first = trees.run_in(a)
        except RuntimeError:
            first = None  # the image's refusal, raised as it is from launch.launch()
        if first is not None and ends is not _launched_onto_another_run:
            assert first.exit_code != 0, first.output
        assert str(a) not in trees.launched, trees.launched
        assert burst.boxes.reservations(SPOT_1) == {}, f"{ends.__name__}: the slot is still reserved"

        second = trees.run_in(b)
        assert second.exit_code == 0, second.output
        assert trees.launched[str(b)] == SPOT_1, trees.launched
        assert burst.created() == [], "the next run bought a server beside a slot nothing used"


class TestABoxThatCannotReserveIsPassedOver:
    def test_the_run_uses_another_machine_and_says_why(self, burst, tmp_path):
        _one_server_one_slot(burst)
        burst.boxes.broken[SPOT_1] = subprocess.CompletedProcess(
            [], 127, "", "bash: line 1: python3: command not found\n"
        )
        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=lambda _: _boot(burst)))
        trees = _Worktrees(burst)
        result = trees.run_in(tmp_path / "a")
        assert result.exit_code == 0, result.output
        assert trees.launched[str(tmp_path / "a")] != SPOT_1
        assert not any(host == SPOT_1 for host, _, _ in burst.boxes.started)
        said = _plain(result.output)
        assert "no run slot reserved on spot-1" in said and "python3: command not found" in said
        assert "admission is unknown" in said


def _launch_refused_by_the_daemon(burst) -> None:
    def refused(observer, mutator, **kw):
        raise lifecycle.DaemonRefused("the daemon refused the handshake")

    burst.monkeypatch.setattr(main.launch_mod, "launch", refused)


class TestAReservationTheRunDoesNotUseIsHandedBack:
    def test_a_launch_that_fails_releases_the_reservation(self, burst, tmp_path):
        _one_server_one_slot(burst)
        _launch_refused_by_the_daemon(burst)

        result = burst.run()

        assert result.exit_code == 2, result.output
        verbs = [(host, args[0]) for host, args in burst.boxes.calls]
        assert verbs == [(SPOT_1, "take"), (SPOT_1, "release")], burst.boxes.calls
        assert burst.boxes.reservations(SPOT_1) == {}


# The machine a process on the workload host is on, by the alias its caller
# addresses it with when REMOTE_TEST_HOST is unset.
_SLOT_TRANSPORT = runtime.run_slot_script
_HERE = runtime.DEFAULT_HOST


def _below_the_transport(burst, here: str = _HERE) -> None:
    """The boxes reached through `runtime.run_remote()` itself, not in its
    place: boxslots keeps its own transport, and `subprocess.run`, as
    run_remote calls it, takes the slot script to the box its argv reaches.
    `ssh <bounds> <alias> <cmd>` runs it on `alias`'s box, and `bash -c
    <cmd>` on `here`'s, the machine this process is on. Every other argv runs
    as it would have (the fast batch's network guard included)."""
    real = subprocess.run

    def run(argv, *args, **kwargs):
        if argv[:1] == ["ssh"] and argv[-1].startswith("python3 - "):
            host, cmd = argv[-2], argv[-1]
        elif argv[:2] == ["bash", "-c"] and argv[2].startswith("python3 - "):
            host, cmd = here, argv[2]
        else:
            return real(argv, *args, **kwargs)
        return burst.boxes.run_remote(
            cmd,
            input=kwargs.get("input"),
            check=kwargs.get("check", False),
            text=kwargs.get("text", False),
            timeout=kwargs.get("timeout"),
            pin_docker=False,
            host=host,
        )

    burst.monkeypatch.setattr(runtime, "run_slot_script", _SLOT_TRANSPORT)
    burst.monkeypatch.setattr(runtime.subprocess, "run", run)


class TestAHandBackReachesTheMachineThatTookIt:
    """cassini-2i57.35, from the review of cassini-2i57.10. The transport ran
    a named machine's command as a local `bash -c` whenever this process was
    on the workload host and the machine was host(). Placement pins host() to
    the machine it chose, so a run started ON the workload host and placed on
    spot-1 reserved there over ssh, before the pin, and handed back after it
    with a `bash -c` on its own box: spot-1's reservation stayed until its
    TTL, and the next run bought a server beside it.

    Through the transport itself (`_below_the_transport`), from the Mac and
    from the workload host alike."""

    @pytest.mark.parametrize("local", ["0", "1"], ids=["from-the-mac", "on-the-workload-host"])
    def test_a_launch_that_fails_hands_the_slot_back_to_the_machine_that_took_it(self, burst, local):
        _one_server_one_slot(burst)
        burst.monkeypatch.setenv("CASSINI_LOCAL", local)
        _below_the_transport(burst)
        _launch_refused_by_the_daemon(burst)

        result = burst.run()

        assert result.exit_code == 2, result.output
        verbs = [(host, args[0]) for host, args in burst.boxes.calls]
        assert verbs == [(SPOT_1, "take"), (SPOT_1, "release")], burst.boxes.calls
        assert burst.boxes.reservations(SPOT_1) == {}, "spot-1 still holds the run's reservation"
        assert "not handed back" not in _plain(result.output), result.output


# The sync and the launch as `cassini run` makes them, under the fakes the
# rest of this file puts in their place (cassini-2i57.43).
_SYNC_TREE = sync_mod.sync_tree
_LAUNCH = launch_mod.launch

# The workload host itself as the fleet's one machine, taking one run.
_HERE_ALONE = f'\n[[machine]]\nname = "{_HERE}"\nmax_runs = 1\n'


def _far(operand: str) -> tuple[str, str] | None:
    """`(alias, path)` for an rsync operand on another machine (`alias:path`);
    None for one on this machine."""
    if operand.startswith(("/", "-")) or ":" not in operand:
        return None
    alias, _, path = operand.partition(":")
    return alias, path


class _OnTheMachinesItReaches:
    """`cassini run`'s own sync and launch, run for real down to the process
    boundary, with every machine they reach standing on this disk.

    `subprocess.run` names the machine each call reaches, as its argv and
    environment say: `ssh <bounds> <alias> <cmd>` reaches `alias`, and `bash
    -c <cmd>` the machine this process is on (`here`); an rsync operand
    `alias:path` reaches `alias` over the copy's ssh hop, and a local
    operand `here`; docker reaches the daemon DOCKER_HOST names,
    `ssh://<alias>`, or `here`'s own when it names none over ssh. Each call
    then runs here: as `bash -c`, as a local rsync, or as the `box`
    fixture's docker on PATH, which records its argv and answers as a box
    with nothing running. The slot script goes to the machine's box in
    FakeBoxes, as `_below_the_transport` sends it. The supervisor's `docker
    run` starts, on the machine whose daemon got it, what that supervisor
    does first: it takes its slot there, adopting the reservation its run id
    names.

    The box's readiness steps stay stubbed, as the `box` fixture and
    TestTheLimitReachesTheSupervisorInItsEnvironment stub them: run here,
    the box copy's reinstall and the preflight's uv install would act on
    this machine's own cassini and uv."""

    def __init__(self, burst, here: str = _HERE) -> None:
        self.burst = burst
        self.here = here
        # (machine, program, over ssh) for each call the sync and the launch
        # made, in order: program "shell", "rsync" or "docker".
        self.reached: list[tuple[str, str, bool]] = []
        # (machine, command) for each shell command among them.
        self.commands: list[tuple[str, str]] = []
        self._real = subprocess.run
        burst.monkeypatch.delenv("DOCKER_HOST", raising=False)
        burst.boxes.base = model.run_root()
        burst.monkeypatch.setattr(sync_mod, "sync_tree", _SYNC_TREE)
        burst.monkeypatch.setattr(main.launch_mod, "launch", _LAUNCH)
        burst.monkeypatch.setattr(sync_mod, "remote_preflight", lambda base: None)
        burst.monkeypatch.setattr(runtime, "run_slot_script", _SLOT_TRANSPORT)
        burst.monkeypatch.setattr(runtime.subprocess, "run", self._run)

    def machines(self) -> set[tuple[str, bool]]:
        """Each machine the calls reached, and whether over ssh."""
        return {(machine, crossed) for machine, _, crossed in self.reached}

    def daemons_exported(self, machine: str) -> list[str]:
        """The DOCKER_HOST each shell command sent to `machine` exports for
        its own docker calls there (runtime.pin_docker_host)."""
        exports = [cmd.split(";", 1)[0] for on, cmd in self.commands if on == machine]
        return [shlex.split(e)[1].removeprefix("DOCKER_HOST=") for e in exports if e.startswith("export DOCKER_HOST=")]

    def _run(self, argv, *args, **kwargs):
        argv = [str(a) for a in argv]
        program = os.path.basename(argv[0])
        env = dict(os.environ) if kwargs.get("env") is None else kwargs["env"]
        if program == "ssh":
            machine, crossed, here = argv[-2], True, ["bash", "-c", argv[-1]]
        elif argv[:2] == ["bash", "-c"]:
            machine, crossed, here = self.here, False, argv
        elif program == "rsync":
            machine, crossed, here = self._rsync(argv)
        elif program == "docker":
            daemon = env.get("DOCKER_HOST", "")
            crossed = daemon.startswith("ssh://")
            machine = daemon.removeprefix("ssh://").split("/", 1)[0] if crossed else self.here
            here = argv
        else:
            return self._real(argv, *args, **kwargs)
        if program in ("ssh", "bash") and here[2].startswith("python3 - "):
            return self.burst.boxes.run_remote(
                here[2],
                input=kwargs.get("input"),
                check=kwargs.get("check", False),
                text=kwargs.get("text", False),
                timeout=kwargs.get("timeout"),
                pin_docker=False,
                host=machine,
            )
        self.reached.append((machine, program if program in ("rsync", "docker") else "shell", crossed))
        if program in ("ssh", "bash"):
            self.commands.append((machine, here[2]))
        done = self._real(here, *args, **{**kwargs, "env": env})
        if program == "docker" and argv[1:2] == ["run"] and lifecycle.SUPERVISOR_IMAGE in argv:
            own = _supervisor_argv(argv)
            limit = _container_env(argv).get(lifecycle.MACHINE_MAX_RUNS_ENV)
            self.burst.boxes.start_supervisor(
                machine, own[own.index("--run-id") + 1], None if limit is None else int(limit)
            )
        return done

    def _rsync(self, argv: list[str]) -> tuple[str, bool, list[str]]:
        """The machine an rsync reaches, and the same copy made on this disk."""
        here: list[str] = []
        far: set[str] = set()
        given = iter(argv)
        for operand in given:
            if operand == "-e":
                next(given)  # the ssh hop: the copy is made on this disk
                continue
            remote = _far(operand)
            if remote is not None:
                far.add(remote[0])
            here.append(operand if remote is None else remote[1])
        if not far:
            return self.here, False, here
        [machine] = far
        return machine, True, here


class TestAPlacedRunSyncsAndLaunchesOnItsMachine:
    """cassini-2i57.43, from cassini-2i57.35. Placement pins host() to the
    machine it chose, and the sync and the launch read their machine from
    host(). On the workload host, they asked only whether this process is on
    the workload host, not whether host() is the machine it is on: a run
    started there and placed on spot-1 synced into the workload host's own
    run root and started its supervisor on the workload host's own daemon.
    The run ran beside the slot it reserved on spot-1, which no supervisor
    adopted, so it waited out its TTL.

    Two runs that start on the workload host still run there: one placed on
    the workload host itself, and one whose caller pinned REMOTE_TEST_HOST,
    which counts as the machine this process is on (runtime.on_host())."""

    @pytest.fixture
    def worktree(self, burst, tmp_path) -> Path:
        """A real git worktree, which the real sync reads its file list from."""
        root = test_per_repo_facts.make_repo(tmp_path, "worktree")
        burst.monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
        burst.monkeypatch.chdir(root)
        return root

    @pytest.mark.parametrize("local", ["0", "1"], ids=["from-the-mac", "on-the-workload-host"])
    def test_the_run_syncs_and_launches_on_the_placed_machine_whose_supervisor_adopts_its_slot(
        self, box, burst, worktree, local
    ):
        _one_server_one_slot(burst)
        burst.monkeypatch.setenv("CASSINI_LOCAL", local)
        reached = _OnTheMachinesItReaches(burst)

        result = burst.run()

        assert result.exit_code == 0, result.output
        assert "placed on spot-1" in _plain(result.output), result.output
        assert {program for _, program, _ in reached.reached} == {"shell", "rsync", "docker"}, reached.reached
        assert reached.machines() == {(SPOT_1, True)}, reached.reached
        # Its own docker calls there reach its own daemon's socket, never an
        # ssh hop back out of the box.
        exported = reached.daemons_exported(SPOT_1)
        assert exported and all(daemon.startswith("unix://") for daemon in exported), reached.commands
        assert [(host, slot) for host, _, slot in burst.boxes.started] == [(SPOT_1, 0)], burst.boxes.started
        assert burst.boxes.waited == [], burst.boxes.waited
        assert burst.boxes.reservations(SPOT_1) == {}, "no supervisor adopted the run's reservation on spot-1"

    def test_a_run_placed_on_the_workload_host_itself_syncs_and_launches_there(self, box, burst, worktree):
        burst.write(_HERE_ALONE, {_HERE: IDLE})
        burst.monkeypatch.setenv("CASSINI_LOCAL", "1")
        reached = _OnTheMachinesItReaches(burst)

        result = burst.run()

        assert result.exit_code == 0, result.output
        assert f"placed on {_HERE}" in _plain(result.output), result.output
        assert {program for _, program, _ in reached.reached} == {"shell", "rsync", "docker"}, reached.reached
        assert reached.machines() == {(_HERE, False)}, reached.reached
        assert [(host, slot) for host, _, slot in burst.boxes.started] == [(_HERE, 0)], burst.boxes.started
        assert burst.boxes.reservations(_HERE) == {}, "no supervisor adopted the run's reservation"

    def test_a_callers_own_remote_test_host_on_the_workload_host_syncs_and_launches_there(self, box, burst, worktree):
        _one_server_one_slot(burst)
        burst.monkeypatch.setenv("CASSINI_LOCAL", "1")
        burst.monkeypatch.setenv(runtime.HOST_ENV, "worker-a-vm")
        reached = _OnTheMachinesItReaches(burst, here="worker-a-vm")

        result = burst.run()

        assert result.exit_code == 0, result.output
        assert "placement skipped" in _plain(result.output), result.output
        assert {program for _, program, _ in reached.reached} == {"shell", "rsync", "docker"}, reached.reached
        assert reached.machines() == {("worker-a-vm", False)}, reached.reached
        # A fleet machine: its slot is reserved there, on its own box
        # (cassini-2i57.59), and its supervisor adopts it.
        assert [(host, args[0]) for host, args in burst.boxes.calls] == [("worker-a-vm", "take")], burst.boxes.calls
        assert [(host, slot) for host, _, slot in burst.boxes.started] == [("worker-a-vm", 0)], burst.boxes.started
        assert burst.boxes.reservations("worker-a-vm") == {}, "no supervisor adopted the run's reservation"


class TestCassiniReapReapsTheBoxItNames:
    """`cassini reap` removes the expired run-slot reservations of one box:
    this process's own, the host REMOTE_TEST_HOST names or the default
    (cassini-9rx5.43). Every fleet box runs it from cron, on the box itself
    (CASSINI_LOCAL=1, cassini/fleet/cloud-init.yaml), where the script must
    run locally against the box's own run root."""

    @pytest.fixture
    def reap(self, burst):
        """`cassini reap` with its container, image and foreign-stack steps
        finding nothing, so only the reservations' reap acts."""
        burst.monkeypatch.setattr(reap_mod, "reap_expired", lambda observer, mutator, **kw: [])
        burst.monkeypatch.setattr(reap_mod, "purge_stale_data", lambda observer, mutator, **kw: [])
        burst.monkeypatch.setattr(main.state, "foreign_compose_projects", lambda observer: [])

        def invoke():
            result = CliRunner().invoke(main.app, ["reap"])
            assert result.exit_code == 0, result.output
            return _plain(result.output)

        return invoke

    @staticmethod
    def _one_expired_one_live(burst, host: str) -> None:
        """`host`'s box with a reservation in slot 0 that is a second past its
        TTL, and one in slot 1 taken a minute ago, while slot 0's still held."""
        box = burst.boxes.dir(host)
        slots.reserve(box, "old-run", count=2, limit=2, now=burst.boxes.now - slots.RESERVATION_TTL_S - 1)
        slots.reserve(box, "new-run", count=2, limit=2, now=burst.boxes.now - 60)

    @pytest.mark.parametrize("pinned", ["worker-a-vm", None], ids=["remote-test-host", "the-default"])
    def test_it_reaps_the_reservations_of_the_host_it_addresses(self, burst, reap, pinned):
        if pinned is not None:
            burst.monkeypatch.setenv(runtime.HOST_ENV, pinned)
        named = pinned or runtime.DEFAULT_HOST
        self._one_expired_one_live(burst, named)

        said = reap()

        assert [(host, args[0]) for host, args in burst.boxes.calls] == [(named, "reap")], burst.boxes.calls
        assert "reaped expired run-slot reservation: slot 0: reservation of run old-run" in said, said
        assert burst.boxes.reservations(named) == {1: "new-run"}

    def test_on_a_fleet_box_its_cron_reaps_the_box_it_runs_on(self, burst, reap):
        burst.monkeypatch.setenv("CASSINI_LOCAL", "1")
        _below_the_transport(burst, here="the-box-itself")
        self._one_expired_one_live(burst, "the-box-itself")

        said = reap()

        assert [(host, args[0]) for host, args in burst.boxes.calls] == [("the-box-itself", "reap")], burst.boxes.calls
        assert "reaped expired run-slot reservation: slot 0: reservation of run old-run" in said, said


class TestTheReservationNamesItsMachine:
    """cassini-2i57.10 (the review's LR-02 and PP-08). The reservation used
    to reach the chosen machine because main's `_asking` set REMOTE_TEST_HOST
    to it around the call and put the old value back, in the main thread,
    while an earlier look's stamping thread could be reading the same
    environment. The machine is a parameter of the transport now
    (boxslots, `run_remote(host=...)`), so nothing in the environment moves
    until placement pins the run's host for its sync and launch."""

    def test_it_reaches_the_chosen_machine_with_remote_test_host_unset_and_the_wait_changes_no_variable(self, burst):
        """worker-a-vm full and an empty spot pool: the run creates a server,
        waits for it, and reserves its slot there on the second look. Every
        script the boxes ran up to the reservation, and every pause of the
        wait, saw the environment the run started with. (The launch fake
        adopts nothing, so the run hands its slot back afterwards, on the
        host placement pinned by then.)"""
        burst.write(EXAMPLE + _spot_pool(), FULL)
        paused: list[dict[str, str]] = []
        burst.boots(on_sleep=lambda polls: paused.append(dict(os.environ)))
        started = dict(os.environ)
        assert runtime.HOST_ENV not in started

        result = burst.run()

        assert result.exit_code == 0, result.output
        made = f"fleet-{burst.only_created()}"
        verbs = [args[:1] for _, args in burst.boxes.calls]
        takes = [host for host, args in burst.boxes.calls if args[:1] == ["take"]]
        assert takes == [made], burst.boxes.calls
        assert paused, "the run never waited"
        through_the_wait = burst.boxes.environ[: verbs.index(["take"]) + 1]
        for seen in [*through_the_wait, *paused]:
            assert runtime.HOST_ENV not in seen, f"REMOTE_TEST_HOST was {seen[runtime.HOST_ENV]!r} during the wait"
            moved = {k: (started.get(k), seen.get(k)) for k in {*started, *seen} if started.get(k) != seen.get(k)}
            assert not moved, f"the wait changed the environment: {moved}"
        # Placement pins the run's host only once it is placed, for the sync and the launch.
        assert burst.seen["sync"] == burst.seen["launch"] == made, burst.seen


# --- The supervisor's side, through the script `cassini run` sends -----------
#
# Run for real: run_remote() under CASSINI_LOCAL=1 is a local `bash -c`, so
# `python3 -` reads cassini/slots.py exactly as a box does, against a
# directory standing in for the box's run root.


def _reserve_here(box: Path, run_id: str, *, limit: int) -> slots.Reservation:
    """`cassini run`'s reservation, on the box this process is on: the
    transport's local `bash -c` under CASSINI_LOCAL=1, its machine named."""
    return boxslots.reserve(str(box), run_id, host=runtime.host(), limit=limit, count=lifecycle.DEFAULT_MAX_PARALLEL)


def _box(tmp_path: Path, cap: int) -> Path:
    box = tmp_path / "box"
    (box / slots.SLOTS_DIR).mkdir(parents=True)
    (box / slots.SLOTS_DIR / slots.CAP_NAME).write_text(f"{cap}\n")
    return box


class TestTheSupervisorAdoptsItsRunsReservation:
    def test_it_runs_in_the_reserved_slot_and_never_takes_a_second(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        box = _box(tmp_path, cap=2)
        other = _reserve_here(box, "other-run", limit=2)
        mine = _reserve_here(box, "my-run", limit=2)
        assert (other.slot, mine.slot) == (0, 1), (other, mine)
        workdir = tmp_path / "work"
        workdir.mkdir()
        seen = tmp_path / "seen"
        # While the run holds its slot, a third run asks for one: slot 0 is
        # the other run's reservation, and slot 1 this run's held slot.
        probe = (
            f"python3 - take {box} third-run 5 5 < {Path(slots.__file__)} > {seen}; "
            "mkdir -p test-results/innet_231126_1200"
        )

        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="my-run",
            wid="sa-aaa",
            base=str(box),
            workdir=str(workdir),
            suites=("unit",),
            command=["bash", "-c", probe],
            max_parallel=5,
        )

        out = capsys.readouterr().out
        assert code == 0, out
        assert "[supervisor] slot 1 acquired for sa-aaa (run my-run)" in out, out
        assert "adopted" in out, out
        refusal = slots.parse_reply(seen.read_text()).refused
        assert refusal is not None, seen.read_text()
        assert "slot 0: reserved by run other-run" in refusal and "slot 1: in use" in refusal, refusal
        assert slots.read_reservation(str(box), 0).run_id == "other-run"
        assert slots.read_reservation(str(box), 1) is None

    def test_an_unreserved_supervisor_waits_for_a_reserved_slot_until_the_ttl(self, tmp_path, monkeypatch):
        """A pinned run's supervisor acquires as it always has, and a slot
        another run reserved is not free to it, until the reservation
        expires; then the supervisor takes the slot and the reservation goes."""
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        box = _box(tmp_path, cap=1)
        taken = _reserve_here(box, "other-run", limit=1)
        assert taken.slot == 0, taken
        reserved_at = slots.read_reservation(str(box), 0).taken_at

        with pytest.raises(slots.SlotsBusy), slots.acquire(str(box), count=5, wait=False):
            pass
        later = reserved_at + slots.RESERVATION_TTL_S + 1
        with slots.acquire(str(box), count=5, wait=False, now=lambda: later) as slot:
            assert slot == 0
            assert slots.read_reservation(str(box), 0) is None

    def test_reap_removes_an_expired_reservation_and_keeps_a_live_one(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        box = _box(tmp_path, cap=2)
        _reserve_here(box, "old-run", limit=2)
        taken_at = slots.read_reservation(str(box), 0).taken_at
        # A second reservation, taken on the box's clock half a TTL later.
        script = Path(slots.__file__)
        halfway = taken_at + slots.RESERVATION_TTL_S / 2
        subprocess.run(
            [sys.executable, str(script), "take", str(box), "new-run", "5", "2", "--now", str(halfway)], check=True
        )
        later = taken_at + slots.RESERVATION_TTL_S + 1

        gone = subprocess.run(
            [sys.executable, str(script), "reap", str(box), "--now", str(later)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

        assert [held.run_id for held in slots.parse_reply(gone).reaped] == ["old-run"], gone
        assert slots.read_reservation(str(box), 0) is None
        assert slots.read_reservation(str(box), 1).run_id == "new-run"


# --- The limit's way to the supervisor (cassini-2i57.22) ----------------------
#
# The supervisor runs from SUPERVISOR_IMAGE, which start_run() builds from
# srccache's clone of origin/main, never from the checkout that launched it:
# a client ahead of origin/main, or one whose cache could not refresh
# (cassini-2i57.68), starts a supervisor running other code than its own.
# That supervisor's argv parser refuses a flag
# it does not know (exit 2: the run never starts) and ignores a variable it
# does not read. So the placed machine's limit rides the supervisor
# container's environment, and its argv stays the one every supervisor
# parses (D4).
#
# Both legs through their own surfaces: the client's real `docker run` argv,
# recorded by test_per_repo_facts's `box` fixture, and the supervisor's own
# entry point fed that argv and that container environment.

_WID = "sa-aaa"


def _supervisor_launch(box, *, command: list[str], **launch) -> list[str]:
    """The argv `docker run` got for the supervisor of one full-run launch."""
    box.reset()
    base = model.run_root()
    launch_mod.launch(
        capabilities.observer(),
        capabilities.mutator(),
        kind=labels.Kind.RUN,
        wid=_WID,
        worktree="aaa",
        branch=None,
        base=base,
        workdir=f"{base}/{_WID}",
        suites=(),
        command=command,
        run_id="placed-run",
        **launch,
    )
    runs = [c for c in box.calls() if c[:1] == ["run"] and lifecycle.SUPERVISOR_IMAGE in c]
    assert len(runs) == 1, f"one supervisor per launch: {box.calls()}"
    return runs[0]


def _container_env(argv: list[str]) -> dict[str, str]:
    """What the supervisor's container is started with on its argv: each
    `-e K=V`. A forwarded variable is a bare `-e NAME`, its value in the
    docker CLI's environment rather than here (cassini-ud13)."""
    head = argv[: argv.index(lifecycle.SUPERVISOR_IMAGE)]
    return dict(head[i + 1].split("=", 1) for i, word in enumerate(head) if word == "-e" and "=" in head[i + 1])


def _supervisor_argv(argv: list[str]) -> list[str]:
    """What the supervisor's own parser reads: everything after the image."""
    return argv[argv.index(lifecycle.SUPERVISOR_IMAGE) + 1 :]


class TestTheLimitReachesTheSupervisorInItsEnvironment:
    @pytest.fixture(autouse=True)
    def _no_box_copy_or_preflight(self, monkeypatch):
        """start_run()'s box-readiness steps, which these launches are not
        about: under CASSINI_LOCAL=1 they would rsync and install into this
        machine's own shared mirror and run a real local preflight
        (tests/test_guards_push_box_copy_stub_required.py)."""
        monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
        monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)

    def test_a_placed_runs_supervisor_refuses_a_lost_reservation_without_queuing(
        self, box, tmp_path, monkeypatch, capsys
    ):
        """worker-a-vm's case: five slot files, a machine that takes one run.
        This run's reservation expired before its supervisor started, and
        another run's supervisor holds a slot. The supervisor refuses,
        preserves that holder and records its own provisioning failure."""
        events = tmp_path / "events"
        argv = _supervisor_launch(box, command=["bash", "-c", f"echo started >> {events}"], machine_max_runs=1)
        base = model.run_root()
        slots.provision(base, count=5)
        long_ago = time.time() - slots.RESERVATION_TTL_S - 60
        assert slots.reserve(base, "placed-run", count=5, limit=1, now=long_ago).slot == 0
        # Another run's supervisor, holding slot 1 as a live run holds it.
        other = os.open(os.path.join(base, slots.SLOTS_DIR, "sa-slot-1"), os.O_RDWR)
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ended: list[float] = []

        def the_other_run_ends(seconds: float) -> None:
            # The supervisor's pause between two looks at the slots.
            if not ended:
                ended.append(seconds)
                with events.open("a") as fh:
                    fh.write("the other run ended\n")
                os.close(other)

        monkeypatch.setattr(
            slots, "time", SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=the_other_run_ends)
        )
        os.makedirs(f"{base}/{_WID}", exist_ok=True)
        for name, value in _container_env(argv).items():
            monkeypatch.setenv(name, value)
        capsys.readouterr()
        try:
            test_per_repo_facts.cassini_supervisor(box, argv, monkeypatch)
        finally:
            if not ended:
                os.close(other)

        out = capsys.readouterr().out
        said = events.read_text().splitlines() if events.exists() else []
        assert said == [] and ended == [], f"{said}\n{out}"
        assert "refused, not queued" in out and "limit of 1 run" in out
        assert "slot 0 acquired" not in out
        record = supervisor.manifest.read_unchecked(f"{base}/{_WID}")
        assert record is not None and record.exit_code == 2
        assert "SlotsBusy" in record.provisioning_error

    def test_the_limit_changes_the_supervisors_environment_and_never_its_argv(self, box):
        """A placed launch and an unplaced one hand the supervisor the same
        argv, so a supervisor built from origin/main parses both; the limit
        is one more variable on the placed one's container. supervisor_spec
        owns that variable: a caller's own environment can neither hand an
        unplaced run a limit nor change a placed run's."""
        command = ["bash", "-c", "true"]
        placed = _supervisor_launch(box, command=command, machine_max_runs=1)
        unplaced = _supervisor_launch(box, command=command)

        assert _supervisor_argv(placed) == _supervisor_argv(unplaced)
        added = set(_container_env(placed).items()) - set(_container_env(unplaced).items())
        assert len(added) == 1, f"the limit is one more variable: {added}"
        [(name, value)] = added
        assert value == "1", added
        assert set(_container_env(unplaced)) == set(_container_env(placed)) - {name}

        forwarded = _supervisor_launch(box, command=command, forward={name: "3"})
        assert name not in _container_env(forwarded), "an unplaced run's supervisor was handed a limit"
        overridden = _supervisor_launch(box, command=command, forward={name: "3"}, machine_max_runs=1)
        assert _container_env(overridden)[name] == "1", "the caller's environment changed a placed run's limit"

    @pytest.mark.parametrize("value", ["0", "two", "-1", "\u00b2"])
    def test_a_supervisor_handed_a_limit_that_is_no_number_of_runs_refuses_to_start(self, monkeypatch, value):
        """Only supervisor_spec writes the variable, from a machine's max_runs, so
        anything else is a fault to say, not a limit to guess."""
        started: list[dict] = []
        monkeypatch.setattr(supervisor, "run", lambda **kw: started.append(kw) or 0)
        monkeypatch.setenv(lifecycle.MACHINE_MAX_RUNS_ENV, value)
        monkeypatch.setattr(
            sys,
            "argv",
            ["cassini-supervisor", "--run-id", "r1", "--wid", _WID, "--base", "/b", "--workdir", "/w", "--", "true"],
        )

        with pytest.raises(SystemExit) as exited:
            supervisor.main()

        assert exited.value.code == 2 and started == [], started
