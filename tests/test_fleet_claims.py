"""Each waiting run claims the server it creates, so no run queues behind another's (cassini-9rx5.34).

The owner's policy (bd memory cassini-fleet-optimizes-for-fastest-execution):
never queue a run behind another; when no machine has a free slot, start a
new server immediately. A server `cassini run` creates for its run carries
that run's claim (`cassini.claimed-by`), written at the create: another
waiting run neither waits for it nor takes it, and creates its own. A
server `cassini fleet up` creates carries none, so the first run that needs
it takes it. A claim is identity, not a deadline: how long it holds is
derived when it is read, from the server's creation (domain.claim_on), so a
claimed server whose run never arrives is anyone's once its claim lapses.

Every test drives the real CLI against a configuration file and a
`CASSINI_FLEET_FAKE` world (tests/test_fleet_burst.py's `burst`). Two
`cassini run` calls waiting at once are two worktrees: the second runs, start
to finish, inside the first one's pause, as a second process would while the
first sleeps. Each run's launch marks the machine it launched on busy in the
world, as its run would be once live.

    two runs wait at once, no free slot?                 two servers, each run on the one it created
    the other run's server is ready first?               not taken: it is that run's
    and its run never arrives?                           anyone's once the claim lapses
    a server `cassini fleet up` made?                    taken by the first run that needs it
    the server this run made is too small?               the next pool is tried once before it waits
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from typer.testing import CliRunner

from cassini import main, runtime
from cassini.fleet import placement
from tests import test_fleet_burst
from tests.fleet_world import IDLE, busy, top_once
from tests.test_fleet_burst import EXAMPLE, FULL, _plain, _pool_of, _spot_pool, _spot_server
from tests.test_fleet_placement import _FakeTime

# test_fleet_burst's fixture: a fleet, a fake world, and `cassini run`.
burst = test_fleet_burst.burst

CLAIM_LABEL = "cassini.claimed-by"


class _Runs:
    """`cassini run` in more than one worktree, each launch recorded by the
    worktree it came from and marking its machine busy in the world."""

    def __init__(self, burst, tmp_path) -> None:
        self.burst = burst
        self.root = str(tmp_path)
        # The worktree root -> the host its run launched on.
        self.launched: dict[str, str] = {}
        burst.monkeypatch.setattr(main.repo, "repo_root", lambda: self.root)

        def launch(observer, mutator, **kw):
            host = runtime.host()
            self.launched[self.root] = host
            burst.update(lambda w: w["machines"].update({host: busy(1)}))
            return SimpleNamespace(name="sa-sup", run_id="r" * 32)

        burst.monkeypatch.setattr(main.launch_mod, "launch", launch)

    def run_in(self, root, *argv: str):
        """`cassini run` in the worktree at `root`, as its own process: the
        host it pins is its own and goes when it ends."""
        os.makedirs(root, exist_ok=True)
        before, self.root = self.root, str(root)
        pinned = {k: os.environ.get(k) for k in (runtime.HOST_ENV, main.HOST_ORIGIN_ENV)}
        cwd = os.getcwd()
        os.chdir(root)
        try:
            return self.burst.run(*argv)
        finally:
            os.chdir(cwd)
            self.root = before
            for key, value in pinned.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def _boot(burst, reading: dict = IDLE) -> None:
    """Every server the provider created and nothing has read yet is
    reachable now, with `reading`."""
    burst.update(
        lambda w: [w["machines"].setdefault(f"fleet-{name}", reading) for name in [c["name"] for c in w["created"]]]
    )


class TestTwoRunsWaitingAtOnceEachGetTheirOwnServer:
    def test_two_waiting_runs_create_two_servers_and_each_lands_on_its_own(self, burst, tmp_path):
        burst.write(EXAMPLE + _spot_pool(max_servers=3), FULL)
        runs = _Runs(burst, tmp_path)
        second: list = []
        # What the provider had been asked for when the second run first
        # paused: by then it has looked once, and created or waited.
        at_its_first_pause: list[list[str]] = []

        def meanwhile(polls: int) -> None:
            if polls == 1:
                # The first run created its server and pauses; the second
                # run starts while that server is still provisioning.
                second.append(runs.run_in(tmp_path / "other"))
            else:
                if polls == 2:
                    at_its_first_pause.append(burst.created())
                # From the second run's first pause on, every server created
                # so far has booted.
                _boot(burst)

        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=meanwhile))

        first = burst.run()

        [other] = second
        assert first.exit_code == 0, first.output
        assert other.exit_code == 0, other.output
        made = burst.created()
        assert len(made) == 2, made
        # It created its own at its first look: it did not wait a look
        # behind the first run's server.
        assert at_its_first_pause == [made], at_its_first_pause
        mine, theirs = made
        assert runs.launched[str(tmp_path)] == f"fleet-{mine}", runs.launched
        assert runs.launched[str(tmp_path / "other")] == f"fleet-{theirs}", runs.launched
        assert f"placed on {mine} (created for this run)" in _plain(first.output), first.output
        assert f"placed on {theirs} (created for this run)" in _plain(other.output), other.output
        assert f"waiting for {mine}" not in _plain(other.output), other.output

    def test_a_server_another_waiting_run_created_is_not_taken_though_it_is_ready(self, burst, tmp_path):
        """Created a minute ago for another run's wait, and already idle:
        it is that run's, which places on it at its next look. This run
        creates its own rather than take it or wait for it."""
        now = datetime.now(timezone.utc)
        claimed = {
            **_spot_server("107", "spot-7"),
            "created_at": (now - timedelta(minutes=1)).isoformat(),
        }
        claimed["labels"] = {**claimed["labels"], CLAIM_LABEL: "sa-0000feed"}
        burst.write(EXAMPLE + _spot_pool(max_servers=3), {**FULL, "fleet-spot-7": IDLE}, [claimed])
        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=lambda polls: _boot(burst)))

        result = burst.run()

        made = burst.only_created()
        assert result.exit_code == 0, result.output
        assert burst.seen["launch"] == f"fleet-{made}", burst.seen
        out = _plain(result.output)
        assert "spot-7" in out and "claimed" in out, out

    def test_a_claimed_server_whose_run_never_arrived_is_anyones_once_the_claim_lapses(self, burst, tmp_path):
        """Created for a wait that gave up or died: past its pool's
        provisioning window and the claim's grace, the claim holds no
        longer, and the next run that needs a machine takes it."""
        now = datetime.now(timezone.utc)
        stale = {**_spot_server("107", "spot-7"), "created_at": (now - timedelta(hours=1)).isoformat()}
        stale["labels"] = {**stale["labels"], CLAIM_LABEL: "sa-0000feed"}
        burst.write(EXAMPLE + _spot_pool(max_servers=3), {**FULL, "fleet-spot-7": IDLE}, [stale])
        clock = burst.boots()

        result = burst.run()

        assert result.exit_code == 0, result.output
        assert burst.created() == [] and clock.sleeps == []
        assert burst.seen["launch"] == "fleet-spot-7", burst.seen

    def test_once_the_claimers_run_is_live_its_servers_other_slot_is_anyones(self, burst, tmp_path):
        """A two-slot server holds the run it was created for: the claim has
        done its work, and the free slot beside that run is anyone's."""
        now = datetime.now(timezone.utc)
        claimed = {**_spot_server("107", "spot-7"), "created_at": (now - timedelta(minutes=5)).isoformat()}
        claimed["labels"] = {**claimed["labels"], CLAIM_LABEL: "sa-0000feed"}
        its_run = {"top_once": top_once(("run", "testing", "sa-0000feed"), total=196.0, used=80.0)}
        burst.write(
            EXAMPLE + _spot_pool(max_servers=3, runs_per_server=2), {**FULL, "fleet-spot-7": its_run}, [claimed]
        )
        clock = burst.boots()

        result = burst.run()

        assert result.exit_code == 0, result.output
        assert burst.created() == [] and clock.sleeps == []
        assert burst.seen["launch"] == "fleet-spot-7", burst.seen


class TestAClaimEndsOnceItsRunHasBeenThere:
    """From the review of cassini-9rx5.34: a claim that held again once its run
    finished made every later run inside the claim window buy a server of its
    own beside an idle one."""

    def test_a_server_whose_claimer_finished_is_taken_by_another_worktrees_run(self, burst, tmp_path):
        now = datetime.now(timezone.utc)
        claimed = {**_spot_server("107", "spot-7"), "created_at": (now - timedelta(minutes=12)).isoformat()}
        claimed["labels"] = {**claimed["labels"], CLAIM_LABEL: "sa-0000feed"}
        finished = {"id": "sa-0000feed", "kind": "run", "phase": "failed", "age_s": 60}
        reading = {"top_once": {**IDLE["top_once"], "runs": [finished]}}
        burst.write(EXAMPLE + _spot_pool(max_servers=3), {**FULL, "fleet-spot-7": reading}, [claimed])
        clock = burst.boots()

        result = burst.run()

        assert result.exit_code == 0, result.output
        assert burst.created() == [] and clock.sleeps == [], "a run bought a server beside an idle one"
        assert burst.seen["launch"] == "fleet-spot-7", burst.seen

    def test_a_rerun_of_the_claiming_worktree_takes_the_server_its_earlier_wait_made(self, burst, tmp_path):
        """The earlier wait gave up while its server was still on its way; the
        rerun of the same worktree waits for that server, not a new one."""
        now = datetime.now(timezone.utc)
        wid = main.worktree_id(str(tmp_path))
        claimed = {**_spot_server("107", "spot-7"), "created_at": (now - timedelta(minutes=12)).isoformat()}
        claimed["labels"] = {**claimed["labels"], CLAIM_LABEL: wid}
        burst.write(EXAMPLE + _spot_pool(max_servers=3), {**FULL, "fleet-spot-7": IDLE}, [claimed])
        clock = burst.boots()

        result = burst.run()

        assert result.exit_code == 0, result.output
        assert burst.created() == [] and clock.sleeps == [], "the rerun bought a server beside its own"
        assert burst.seen["launch"] == "fleet-spot-7", burst.seen


class TestAServerFleetUpMadeIsShared:
    def test_a_server_made_by_fleet_up_is_taken_by_the_first_run_that_needs_it(self, burst, tmp_path):
        burst.write(EXAMPLE + _spot_pool(max_servers=3), FULL)
        up = CliRunner().invoke(main.app, ["fleet", "up", "--count", "1", "--apply"])
        assert up.exit_code == 0, up.output
        made = burst.only_created()
        assert CLAIM_LABEL not in burst.world()["created"][0]["labels"]
        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=lambda polls: _boot(burst)))

        result = burst.run()

        assert result.exit_code == 0, result.output
        assert burst.created() == [made], "the run created a server beside the one fleet up made"
        assert burst.seen["launch"] == f"fleet-{made}", burst.seen

    def test_the_server_a_run_creates_carries_its_claim_and_fleet_up_s_does_not(self, burst, tmp_path):
        burst.write(EXAMPLE + _spot_pool(max_servers=3), FULL)
        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=lambda polls: _boot(burst)))
        assert burst.run().exit_code == 0
        up = CliRunner().invoke(main.app, ["fleet", "up", "--count", "1", "--apply"])
        assert up.exit_code == 0, up.output
        by_run, by_up = burst.world()["created"]
        wid = main.worktree_id(str(tmp_path))
        assert by_run["labels"].get(CLAIM_LABEL) == wid, by_run["labels"]
        assert CLAIM_LABEL not in by_up["labels"], by_up["labels"]

    def test_fleet_up_counts_no_free_slot_another_runs_claim_holds(self, burst, tmp_path):
        """`cassini fleet up` with no --count makes a server only when no
        machine has a free run slot. A slot on a server created for another
        run's wait is that run's, not free."""
        now = datetime.now(timezone.utc)
        claimed = {**_spot_server("107", "spot-7"), "created_at": (now - timedelta(minutes=1)).isoformat()}
        claimed["labels"] = {**claimed["labels"], CLAIM_LABEL: "sa-0000feed"}
        burst.write(EXAMPLE + _spot_pool(max_servers=3), {**FULL, "fleet-spot-7": IDLE}, [claimed])

        up = CliRunner().invoke(main.app, ["fleet", "up", "--apply"])

        assert up.exit_code == 0, up.output
        [made] = burst.created()
        assert _pool_of(made) == "spot"
        assert CLAIM_LABEL not in burst.world()["created"][0]["labels"]


# --- a server too small for the run (cassini-9rx5.25's follow-up) ------------

# A first pool whose servers are too small for the run's 65 GB, and a second
# whose servers fit it.
SMALL_THEN_BIG = (
    EXAMPLE
    + _spot_pool(max_servers=3).replace('name = "spot"', 'name = "small"')
    + _spot_pool(max_servers=3).replace('name = "spot"', 'name = "big"')
)


class TestAServerTooSmallForTheRunTriesTheNextPool:
    def test_an_undersized_server_is_followed_by_one_from_the_next_pool(self, burst, tmp_path):
        burst.write(SMALL_THEN_BIG, FULL)
        small = {"top_once": top_once(total=64.0, used=4.0)}

        def booted(polls: int) -> None:
            for name in burst.created():
                reading = small if _pool_of(name) == "small" else IDLE
                burst.update(lambda w, n=name, r=reading: w["machines"].setdefault(f"fleet-{n}", r))

        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=booted))

        result = burst.run("--fleet-wait", "300")

        assert result.exit_code == 0, result.output
        made = burst.created()
        assert [_pool_of(n) for n in made] == ["small", "big"], made
        assert burst.seen["launch"] == f"fleet-{made[1]}", burst.seen
        out = _plain(result.output)
        assert f"{made[0]} 60 GB available" in out, out

    def test_once_every_pool_made_one_too_small_it_waits_and_says_why(self, burst, tmp_path):
        burst.write(SMALL_THEN_BIG, FULL)
        small = {"top_once": top_once(total=64.0, used=4.0)}

        def booted(polls: int) -> None:
            for name in burst.created():
                burst.update(lambda w, n=name: w["machines"].setdefault(f"fleet-{n}", small))

        clock = _FakeTime(on_sleep=booted)
        burst.monkeypatch.setattr(placement, "time", clock)

        result = burst.run("--fleet-wait", "300")

        assert result.exit_code == 2, result.output
        made = burst.created()
        assert [_pool_of(n) for n in made] == ["small", "big"], made
        assert "launch" not in burst.seen
        # cassini-2i57.58: one probe pause per created server until it
        # answers, then the whole pauses of the looks after it (nothing is
        # watched once a server is read), and what the wait had left.
        assert clock.sleeps == [
            placement.CREATED_PROBE_PAUSE_S,
            placement.CREATED_PROBE_PAUSE_S,
            60.0,
            60.0,
            60.0,
            60.0,
            50.0,
        ]
        assert sum(clock.sleeps) == 300.0, clock.sleeps
        out = _plain(result.output)
        assert "creating no more servers for this run" in out, out

    def test_a_wait_that_ends_names_the_server_too_small_and_the_one_on_its_way_apart(self, burst, tmp_path):
        """The small pool's server booted too small; the big pool's never
        became reachable before --fleet-wait ran out. Each is said as it is."""
        burst.write(SMALL_THEN_BIG, FULL)
        small = {"top_once": top_once(total=64.0, used=4.0)}

        def booted(polls: int) -> None:
            for name in burst.created():
                if _pool_of(name) == "small":
                    burst.update(lambda w, n=name: w["machines"].setdefault(f"fleet-{n}", small))

        burst.monkeypatch.setattr(placement, "time", _FakeTime(on_sleep=booted))

        result = burst.run("--fleet-wait", "180")

        assert result.exit_code == 2, result.output
        first, second = burst.created()
        out = _plain(result.output)
        assert f"created {first} for this run; it is reachable and does not fit it" in out, out
        assert f"created {second} for this run, not reachable yet" in out, out
