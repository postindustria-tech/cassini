"""A worktree's rerun goes back to the machine its last full run used, while that machine is free (cassini-2i57.11).

The owner (2026-11-23): "the winning pattern is to provision a VM, keep it
for 1-slot reruns and avoid parallel runs". A worktree's full run goes first
to the machine its last full run launched to, which this machine's launch
record names, when that machine is still in the fleet and the run fits it:
a free run slot (every machine takes one full run, so free means no full run
there), enough memory, and no other waiting run's claim on it. Ahead of the
pool order, permanent machines included; otherwise the usual order
(worker-a-vm, AWS spot, AWS on-demand, Hetzner).

Every test drives the real CLI on the routing world (tests/test_fleet_routing.py):
the first `cassini run` goes through the real `launch.launch()`, which
writes the real launch record, and the rerun reads it as a new process
would. Each machine's run slots are a FakeBoxes directory; the first run's
reservation is never adopted there (its supervisor is faked), so each test
lets it lapse, as a run that finished leaves its slot.

    a rerun, its last machine free and worker-a-vm free too?   its last machine
    and that machine busy with another run?                    pool order: worker-a-vm
    another worktree, both free?                               pool order: worker-a-vm
    its last machine free but short of memory for the run?     pool order: worker-a-vm
    its last machine free but claimed by another waiting run?  pool order: worker-a-vm
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from cassini import main, runtime, slots
from cassini.fleet import service
from tests import test_fleet_routing
from tests.fleet_box import FakeBoxes
from tests.fleet_world import IDLE, busy, server, top_once

# The routing world, a fixture: the real launch writes the launch record.
world = test_fleet_routing.world

# Every machine takes one full run (owner, 2026-11-23): worker-a-vm and each
# AWS spot server alike.
CONFIG = """
[[machine]]
name = "worker-a-vm"
max_runs = 1

[[pool]]
name = "spot"
provider = "aws"
profile = "cassini-fleet"
market = "spot"
max_servers = 3
runs_per_server = 1
server_types = ["m7a.12xlarge"]
locations = ["eu-central-1a"]
image = "cassini-box"
archive_root = "/srv/fleet-archive"
"""

SPOT_7 = "fleet-spot-7"


def _spot_7(**labels: str) -> dict:
    return server("i-0abc0007", "spot-7", pool="spot", provider="aws", **labels)


@pytest.fixture
def boxes(world, tmp_path, monkeypatch):
    """The machines' run slots, where this test can let a reservation lapse."""
    made = FakeBoxes(tmp_path / "slots")
    monkeypatch.setattr(runtime, "run_slot_script", made.run_slot_script)
    yield made
    made.close()


def _last_run_on_spot_7(world, boxes) -> None:
    """The worktree's full run, placed on spot-7 while worker-a-vm was busy;
    then its slot frees, as when that run has finished."""
    world.placed_run(CONFIG, {"worker-a-vm": busy(1), SPOT_7: IDLE}, [_spot_7()])
    assert boxes.reservations(SPOT_7), "the first run reserved nothing on spot-7"
    boxes.now += slots.RESERVATION_TTL_S + 1


def _rerun(world, machines: dict, servers: list | None = None) -> str:
    """`cassini run --detach` against `machines`; the host it launched on."""
    world.write(CONFIG, machines, [_spot_7()] if servers is None else servers)
    result = world.invoke("run", "--detach")
    assert result.exit_code == 0, result.output
    [host] = {host for name, host in world.reads if name == "start_run"}
    return host


class TestARerunGoesBackToItsLastMachine:
    def test_it_lands_on_spot_7_while_spot_7_is_free_even_with_example_free(self, world, boxes):
        _last_run_on_spot_7(world, boxes)

        assert _rerun(world, {"worker-a-vm": IDLE, SPOT_7: IDLE}) == SPOT_7

    def test_while_spot_7_is_busy_it_goes_by_pool_order(self, world, boxes):
        _last_run_on_spot_7(world, boxes)

        assert _rerun(world, {"worker-a-vm": IDLE, SPOT_7: busy(1)}) == "worker-a-vm"

    def test_another_worktree_does_not_take_the_affinity(self, world, boxes, tmp_path, monkeypatch):
        _last_run_on_spot_7(world, boxes)
        other = tmp_path / "other-worktree"
        other.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(other))
        monkeypatch.chdir(other)
        assert main.worktree_id(str(other)) != world.wid

        assert _rerun(world, {"worker-a-vm": IDLE, SPOT_7: IDLE}) == "worker-a-vm"

    def test_spot_7_short_of_memory_for_the_run_goes_by_pool_order(self, world, boxes):
        """The profile's run needs 65 GB; spot-7 has 196 GB with 150 in use
        by something that is not a run."""
        _last_run_on_spot_7(world, boxes)
        crowded = {"top_once": top_once(used=150.0)}

        assert _rerun(world, {"worker-a-vm": IDLE, SPOT_7: crowded}) == "worker-a-vm"

    def test_spot_7_claimed_by_another_waiting_run_goes_by_pool_order(self, world, boxes):
        """spot-7, made again for another worktree's waiting run a minute ago,
        carries that run's claim: it was created for that run."""
        _last_run_on_spot_7(world, boxes)
        just_made = datetime.now(timezone.utc) - timedelta(minutes=1)
        claimed = server(
            "i-0abc0077",
            "spot-7",
            pool="spot",
            provider="aws",
            created=just_made,
            **{"cassini.claimed-by": "sa-another-worktree"},
        )

        assert _rerun(world, {"worker-a-vm": IDLE, SPOT_7: IDLE}, [claimed]) == "worker-a-vm"


def test_the_record_the_rerun_reads_is_the_first_runs_own(world, boxes):
    """Not vacuous: the first run's launch record names spot-7, so the rerun
    has an affinity to read."""
    _last_run_on_spot_7(world, boxes)

    assert service.launch_host(world.wid) == SPOT_7
