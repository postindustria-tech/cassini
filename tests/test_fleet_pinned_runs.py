"""A full run pinned to a fleet machine at its full-run limit is refused, never queued (cassini-2i57.59).

Found on 2026-11-25: fora's run, launched with REMOTE_TEST_HOST set, landed on
worker-a-vm 34 s after a placed salesagent run had reserved its only full-run
slot. A run nobody placed carried no limit, so its supervisor was admitted
against the box's cap of 2, and both ran: two full runs on a machine whose
limit is one. The owner's rules (bd memory
cassini-fleet-optimizes-for-fastest-execution): never oversubscribe a
machine, and never queue a run behind another.

The owner's decision (2026-11-25): such a run is refused. When the fleet
configuration names the pinned host, `cassini run` reserves its slot there
before the sync, against that machine's own limit (its max_runs; a pool
server's runs_per_server), through the same admission a placed run's
reservation takes on the box (cassini/slots.py's _admit, under the box's
admission lock). When the box refuses, the run exits 2 (fleet/exits.py's
REFUSED) with nothing synced or launched, says why, and says to unset
REMOTE_TEST_HOST so the fleet places it. A host the configuration does not
name, or no fleet at all, keeps the box's cap.

Every `cassini run` here is the real CLI against a configuration file and a
`CASSINI_FLEET_FAKE` world (tests/test_fleet_burst.py's `burst`), with each
machine's run slots in a directory of their own (tests/fleet_box.py's
FakeBoxes), where the reservation script runs and each launch starts what
the run's supervisor starts with.

    a pinned run on a machine at its limit?           exit 2, nothing synced or launched, says why and to unset it
      (a placed run's reservation, a full run's slot,   and no box queues it, or keeps a reservation for it
      a holder that records nothing)
    the fora incident: pinned while a placed run      refused; the placed run goes on
      syncs on that machine's one slot?
    a pool server at its runs_per_server?             refused the same way, though its box has a free slot file
    a slice on the machine?                           never counts: the pinned run is reserved and adopted
    below the limit?                                  reserved before the sync, adopted, launched with the limit
    a rerun once the previous pinned run ended?       admitted to the slot that run let go
    its sync or its launch fails?                     the slot is handed back, and the next pinned run takes it
    this worktree's own run already live there?       it attaches; nothing is reserved, nothing said of a slot
    and --fail-if-running?                            exit 1; nothing is reserved, nothing said of a slot
    a host the configuration does not name            the box's cap decides, as before, and the banner says so
      (fleet-spot-x, fleet-nopool-1 included)?
    no fleet configured?                              the box's cap decides, as before
    a configuration that cannot be read?              the box's cap decides, and the banner says why
    a box that cannot be asked?                       refused before sync; unknown admission is not permission
    a machine that takes no full run (max_runs 0)?    refused without asking its box
    and what does `cassini run --help` say?           the refusal, its exit, and what to unset
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cassini import labels, lifecycle, main, runtime
from cassini.fleet import exits as fleet_exits
from tests import test_fleet_burst
from tests.test_fleet_burst import _plain, _spot_pool, _spot_server
from tests.test_fleet_placement import IDLE
from tests.test_fleet_slot_reservations import _example_free, _pinned_hosts_have_memory, _Worktrees

# test_fleet_burst's fixture: a fleet, a fake world, and `cassini run`.
burst = test_fleet_burst.burst

EXAMPLE = "worker-a-vm"
SPOT_1 = "fleet-spot-1"
# What the refusal tells its caller to do, in the owner's words.
UNSET = "Unset REMOTE_TEST_HOST so the fleet places the run"
# Another full run's id, as its supervisor's holder record names it.
OTHER_RUN = "f" * 32
# The kinds a supervisor records for the slot it holds.
FULL_RUN, SLICE = labels.Kind.RUN.value, labels.Kind.TEST.value


class _Runs(_Worktrees):
    """`cassini run` in several worktrees (tests/test_fleet_slot_reservations.py),
    and which of them synced."""

    def __init__(self, burst) -> None:
        super().__init__(burst)
        self.synced: list[str] = []

    def _sync(self, *a, **k) -> None:
        self.synced.append(self.root)
        super()._sync(*a, **k)

    def pinned(self, root: Path, host: str = EXAMPLE, *argv: str):
        """`cassini run` in the worktree at `root`, with REMOTE_TEST_HOST=`host`."""
        return self.run_in(root, *argv, env={runtime.HOST_ENV: host})


def _taken(burst, host: str) -> list[str]:
    """Each reservation the slot script was asked to take on `host`, by run id."""
    return [args[2] for on, args in burst.boxes.calls if on == host and args[:1] == ["take"]]


def _verbs(burst, host: str) -> list[str]:
    """Each run of the slot script on `host`, by its verb, in order."""
    return [args[0] for on, args in burst.boxes.calls if on == host and args]


def _live_here(burst) -> None:
    """This worktree's own full run is live on the pinned host."""
    burst.monkeypatch.setattr(main.state, "is_live", lambda *a, **k: True)
    burst.monkeypatch.setattr(
        main.state, "resolve_supervisor", lambda *a, **k: main.state.SupervisorMatch(ids=("sa-sup",))
    )


def _refused_by_the_daemon(*a, **k):
    raise lifecycle.DaemonRefused("the daemon refused the handshake")


def _sync_fails(burst, runs: _Runs, root: Path) -> None:
    runs.during_sync[str(root)] = _refused_by_the_daemon


def _launch_fails(burst, runs: _Runs, root: Path) -> None:
    launch = runs._launch

    def refused(observer, mutator, **kw):
        if runs.root == str(root):
            _refused_by_the_daemon()
        return launch(observer, mutator, **kw)

    burst.monkeypatch.setattr(main.launch_mod, "launch", refused)


def _assert_refused(result, runs: _Runs, root: Path) -> str:
    """The run at `root` was refused: exit 2, nothing synced or launched,
    and the refusal says to unset REMOTE_TEST_HOST. Returns what it said."""
    said = _plain(result.output)
    assert result.exit_code == fleet_exits.REFUSED, said
    assert str(root) not in runs.synced, f"a refused run synced: {runs.synced}"
    assert str(root) not in runs.launched, f"a refused run launched: {runs.launched}"
    assert "nothing was synced or launched" in said, said
    assert UNSET in said, said
    assert "never queued" in said, said
    return said


class TestAPinnedRunOnAMachineAtItsLimitIsRefused:
    """worker-a-vm takes one full run at a time (max_runs 1) while its box
    has five slot files (`.cap` 5, as the real one has two): only the
    machine's limit can refuse the second run, never the box's cap."""

    def test_beside_a_full_runs_supervisor_it_launches_nothing_and_says_why(self, burst, tmp_path):
        _example_free(burst, max_runs=1)
        _pinned_hosts_have_memory(burst)
        burst.boxes.start_supervisor(EXAMPLE, OTHER_RUN, 1, kind=FULL_RUN)
        runs = _Runs(burst)

        result = runs.pinned(tmp_path / "pinned")

        said = _assert_refused(result, runs, tmp_path / "pinned")
        assert "worker-a-vm" in said and "limit of 1 run(s) is reached" in said, said
        assert f"run {OTHER_RUN}, a full run" in said, f"the refusal does not name what holds the slot: {said}"
        assert "takes 1 full run(s) at once: its max_runs in" in said, said
        assert burst.boxes.waited == [], f"a supervisor queued: {burst.boxes.waited}"
        assert burst.boxes.reservations(EXAMPLE) == {}, "the refused run left a reservation on the box"

    def test_a_holder_that_records_nothing_counts_as_a_full_run(self, burst, tmp_path):
        """A supervisor older than the holder record, or one killed since,
        names no run: unknown is never free (cassini-2i57.25)."""
        _example_free(burst, max_runs=1)
        _pinned_hosts_have_memory(burst)
        burst.boxes.hold_like_old_supervisor(EXAMPLE)
        runs = _Runs(burst)

        result = runs.pinned(tmp_path / "pinned")

        said = _assert_refused(result, runs, tmp_path / "pinned")
        assert "slot 0: in use by a run" in said, said
        assert burst.boxes.reservations(EXAMPLE) == {}

    def test_while_a_placed_run_syncs_on_its_one_slot_the_pinned_run_is_refused_and_the_placed_one_goes_on(
        self, burst, tmp_path
    ):
        """The incident: a placed run reserved worker-a-vm's only full-run
        slot and was still syncing when a pinned run started there."""
        _example_free(burst, max_runs=1)
        _pinned_hosts_have_memory(burst)
        runs = _Runs(burst)
        placed, pinned = tmp_path / "placed", tmp_path / "pinned"
        results = {}
        runs.during_sync[str(placed)] = lambda: results.update(pinned=runs.pinned(pinned))

        results["placed"] = runs.run_in(placed)

        assert results["placed"].exit_code == 0, results["placed"].output
        assert runs.launched == {str(placed): EXAMPLE}, runs.launched
        said = _assert_refused(results["pinned"], runs, pinned)
        placed_id = runs.launch_kw[str(placed)]["run_id"]
        assert f"reserved by run {placed_id}" in said, f"the refusal does not name the reservation: {said}"
        assert [(host, run_id) for host, run_id, _ in burst.boxes.started] == [(EXAMPLE, placed_id)]
        assert burst.boxes.waited == [], burst.boxes.waited

    def test_a_pool_server_at_its_runs_per_server_is_refused_though_its_box_has_a_free_slot_file(self, burst, tmp_path):
        burst.write(_spot_pool(max_servers=1, runs_per_server=1), {SPOT_1: IDLE}, [_spot_server("101", "spot-1")])
        burst.boxes.caps[SPOT_1] = 2
        _pinned_hosts_have_memory(burst)
        burst.boxes.start_supervisor(SPOT_1, OTHER_RUN, 1, kind=FULL_RUN)
        runs = _Runs(burst)

        result = runs.pinned(tmp_path / "pinned", SPOT_1)

        said = _assert_refused(result, runs, tmp_path / "pinned")
        assert "spot-1 takes 1 full run(s) at once: pool spot (aws spot)'s runs_per_server in" in said, said
        assert "limit of 1 run(s) is reached" in said, said
        assert burst.boxes.reservations(SPOT_1) == {}

    def test_a_machine_that_takes_no_full_run_is_refused_without_asking_its_box(self, burst, tmp_path):
        _example_free(burst, max_runs=0)
        _pinned_hosts_have_memory(burst)
        runs = _Runs(burst)

        result = runs.pinned(tmp_path / "pinned")

        said = _assert_refused(result, runs, tmp_path / "pinned")
        assert "worker-a-vm takes no full run: its max_runs in" in said and "is 0" in said, said
        assert _taken(burst, EXAMPLE) == [], burst.boxes.calls


class TestAPinnedRunWithRoomTakesItsSlotAsAPlacedRunDoes:
    def test_below_its_limit_it_reserves_before_the_sync_and_its_supervisor_adopts_the_slot(self, burst, tmp_path):
        _example_free(burst, max_runs=2)
        _pinned_hosts_have_memory(burst)
        burst.boxes.start_supervisor(EXAMPLE, OTHER_RUN, 2, kind=FULL_RUN)
        runs = _Runs(burst)
        root = tmp_path / "pinned"
        reserved_at_sync = {}
        runs.during_sync[str(root)] = lambda: reserved_at_sync.update(burst.boxes.reservations(EXAMPLE))

        result = runs.pinned(root)

        said = _plain(result.output)
        assert result.exit_code == 0, said
        assert runs.launched == {str(root): EXAMPLE}, runs.launched
        run_id = runs.launch_kw[str(root)]["run_id"]
        assert reserved_at_sync == {1: run_id}, f"no slot was reserved for the run before its sync: {reserved_at_sync}"
        assert runs.launch_kw[str(root)]["machine_max_runs"] == 2, runs.launch_kw[str(root)]
        assert (EXAMPLE, run_id, 1) in burst.boxes.started, burst.boxes.started
        assert burst.boxes.reservations(EXAMPLE) == {}, "its supervisor did not adopt the reservation"
        assert "placement skipped" in said, said
        assert "run slot 1 reserved on worker-a-vm for this run, before the sync" in said, said

    def test_a_rerun_once_the_previous_pinned_run_ended_is_admitted_to_the_slot_it_let_go(self, burst, tmp_path):
        _example_free(burst, max_runs=1)
        _pinned_hosts_have_memory(burst)
        runs = _Runs(burst)
        root = tmp_path / "pinned"
        first = runs.pinned(root)
        assert first.exit_code == 0, first.output
        first_id = runs.launch_kw[str(root)]["run_id"]
        burst.boxes.end_supervisor(EXAMPLE, first_id)

        again = runs.pinned(root)

        assert again.exit_code == 0, again.output
        second_id = runs.launch_kw[str(root)]["run_id"]
        assert second_id != first_id, "the rerun reused its predecessor's run id"
        assert burst.boxes.started == [(EXAMPLE, first_id, 0), (EXAMPLE, second_id, 0)], burst.boxes.started
        assert burst.boxes.waited == [] and burst.boxes.reservations(EXAMPLE) == {}, burst.boxes.waited

    @pytest.mark.parametrize("ends", [_sync_fails, _launch_fails], ids=lambda ends: ends.__name__.lstrip("_"))
    def test_a_sync_or_launch_that_fails_hands_the_slot_back_and_the_next_pinned_run_takes_it(
        self, burst, tmp_path, ends
    ):
        _example_free(burst, max_runs=1)
        _pinned_hosts_have_memory(burst)
        runs = _Runs(burst)
        failed, next_run = tmp_path / "failed", tmp_path / "next"
        ends(burst, runs, failed)

        result = runs.pinned(failed)

        assert result.exit_code == 2, result.output
        assert str(failed) not in runs.launched, runs.launched
        assert _verbs(burst, EXAMPLE) == ["take", "release"], burst.boxes.calls
        assert burst.boxes.reservations(EXAMPLE) == {}, "the failed run's slot is still reserved"
        assert "not handed back" not in _plain(result.output), result.output

        result = runs.pinned(next_run)

        assert result.exit_code == 0, result.output
        assert (EXAMPLE, runs.launch_kw[str(next_run)]["run_id"], 0) in burst.boxes.started, burst.boxes.started

    def test_a_slice_on_the_machine_never_counts_against_its_full_run_limit(self, burst, tmp_path):
        _example_free(burst, max_runs=1)
        _pinned_hosts_have_memory(burst)
        burst.boxes.start_supervisor(EXAMPLE, OTHER_RUN, None, kind=SLICE)
        runs = _Runs(burst)

        result = runs.pinned(tmp_path / "pinned")

        assert result.exit_code == 0, result.output
        run_id = runs.launch_kw[str(tmp_path / "pinned")]["run_id"]
        assert (EXAMPLE, run_id, 1) in burst.boxes.started, burst.boxes.started
        assert burst.boxes.waited == [], burst.boxes.waited

    @pytest.mark.parametrize("unreadable", [False, True], ids=["fleet-machine", "unreadable-configuration"])
    def test_this_worktrees_own_run_live_there_is_attached_to_and_nothing_is_reserved_or_said(
        self, burst, tmp_path, unreadable
    ):
        """Its own run holds the machine's one slot: the run attaches, as
        it always has, the limit refuses nothing, and nothing is said of a
        slot it never takes (the lead's review)."""
        _example_free(burst, max_runs=1)
        if unreadable:
            burst.config.write_text("[[machine]\nname = ")
        _pinned_hosts_have_memory(burst)
        burst.boxes.start_supervisor(EXAMPLE, OTHER_RUN, 1, kind=FULL_RUN)
        _live_here(burst)
        runs = _Runs(burst)

        result = runs.pinned(tmp_path / "pinned")

        said = _plain(result.output)
        assert result.exit_code == 0, said
        assert "ATTACHING" in said, said
        assert runs.launched == {} and runs.synced == [], (runs.launched, runs.synced)
        assert _taken(burst, EXAMPLE) == [], burst.boxes.calls
        assert "full run(s) at once" not in said and "cap limits" not in said, said
        assert "invalid fleet configuration" not in said, said

    def test_fail_if_running_beside_its_live_run_takes_and_says_nothing_of_a_slot(self, burst, tmp_path):
        _example_free(burst, max_runs=1)
        _pinned_hosts_have_memory(burst)
        burst.boxes.start_supervisor(EXAMPLE, OTHER_RUN, 1, kind=FULL_RUN)
        _live_here(burst)
        runs = _Runs(burst)

        result = runs.pinned(tmp_path / "pinned", EXAMPLE, "--fail-if-running")

        said = _plain(result.output)
        assert result.exit_code == 1, said
        assert "refusing, per --fail-if-running" in said, said
        assert runs.launched == {} and runs.synced == [], (runs.launched, runs.synced)
        assert burst.boxes.calls == [], burst.boxes.calls
        assert "full run(s) at once" not in said, said

    def test_a_box_that_cannot_be_asked_refuses_before_sync(self, burst, tmp_path):
        _example_free(burst, max_runs=1)
        _pinned_hosts_have_memory(burst)
        burst.boxes.broken[EXAMPLE] = subprocess.CompletedProcess(
            [], 127, "", "bash: line 1: python3: command not found\n"
        )
        runs = _Runs(burst)

        result = runs.pinned(tmp_path / "pinned")

        said = _plain(result.output)
        assert result.exit_code == 2, said
        assert runs.synced == [] and runs.launched == {}
        assert "could not reserve a run slot on worker-a-vm" in said
        assert "python3: command not found" in said and "admission is unknown" in said


class TestAHostOutsideTheFleetKeepsTheBoxsCap:
    """The cap decides, as it did for every pinned run before: a full run
    holds slot 0 of a two-slot box, and the pinned run takes slot 1."""

    @pytest.mark.parametrize(
        "host",
        [
            "elsewhere",
            # A fleet- alias whose server name is not <pool>-<n>: no server of pool spot's.
            "fleet-spot-x",
            # A fleet- alias of a pool the configuration does not have.
            "fleet-nopool-1",
        ],
    )
    def test_a_host_the_configuration_does_not_name_is_limited_by_its_cap_only(self, burst, tmp_path, host):
        _example_free(burst, max_runs=1)
        _pinned_hosts_have_memory(burst)
        burst.boxes.caps[host] = 2
        burst.boxes.start_supervisor(host, OTHER_RUN, None, kind=FULL_RUN)
        runs = _Runs(burst)

        result = runs.pinned(tmp_path / "pinned", host)

        said = _plain(result.output)
        assert result.exit_code == 0, said
        assert runs.launched == {str(tmp_path / "pinned"): host}, runs.launched
        assert runs.launch_kw[str(tmp_path / "pinned")].get("machine_max_runs") is None, runs.launch_kw
        assert _taken(burst, host) == [], burst.boxes.calls
        assert [slot for on, _, slot in burst.boxes.started if on == host] == [0, 1]
        named = f"'{host}' (from REMOTE_TEST_HOST) is not a machine of the fleet configuration"
        assert f"{named}, so only its box's cap limits this run" in said, said

    def test_with_no_fleet_configured_the_cap_decides(self, burst, tmp_path):
        _example_free(burst, max_runs=1)
        burst.monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(tmp_path / "absent.toml"))
        _pinned_hosts_have_memory(burst)
        burst.boxes.caps[EXAMPLE] = 2
        burst.boxes.start_supervisor(EXAMPLE, OTHER_RUN, None, kind=FULL_RUN)
        runs = _Runs(burst)

        result = runs.pinned(tmp_path / "pinned")

        assert result.exit_code == 0, result.output
        assert runs.launched == {str(tmp_path / "pinned"): EXAMPLE}, runs.launched
        assert runs.launch_kw[str(tmp_path / "pinned")].get("machine_max_runs") is None, runs.launch_kw
        assert burst.boxes.calls == [], burst.boxes.calls

    def test_a_configuration_that_cannot_be_read_leaves_the_cap_and_says_so(self, burst, tmp_path):
        """A placed run refuses an invalid configuration and says to set
        REMOTE_TEST_HOST; a pinned run is that way out, so it is not refused."""
        _example_free(burst, max_runs=1)
        burst.config.write_text("[[machine]\nname = ")
        _pinned_hosts_have_memory(burst)
        runs = _Runs(burst)

        result = runs.pinned(tmp_path / "pinned")

        said = _plain(result.output)
        assert result.exit_code == 0, said
        assert runs.launched == {str(tmp_path / "pinned"): EXAMPLE}, runs.launched
        assert runs.launch_kw[str(tmp_path / "pinned")].get("machine_max_runs") is None, runs.launch_kw
        assert "invalid fleet configuration" in said, said
        assert "so only its box's cap limits this run" in said, said
        assert burst.boxes.calls == [], burst.boxes.calls


class TestTheHelpSaysWhatAPinnedRunGivesUp:
    def test_run_help_states_the_refusal_its_exit_and_what_to_unset(self):
        out = " ".join(CliRunner().invoke(main.app, ["run", "--help"]).output.split())
        assert "only the box's own cap limits" not in out, out
        assert "refuses the run: exit 2, nothing synced or launched, never queued" in out, out
        assert "unset REMOTE_TEST_HOST so the fleet places it" in out, out
        assert "only its box's cap limits it" in out, out

    def test_the_primer_no_longer_says_a_pinned_run_can_share_a_machine_with_a_placed_one(self):
        primer = " ".join(main.PRIMER.split())
        assert "share the machine with a placed run" not in primer, primer
        assert "refused" in primer and "unset REMOTE_TEST_HOST" in primer, primer
