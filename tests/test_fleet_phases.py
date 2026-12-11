"""A fleet server's phase and capacity, as one look observes them (cassini-2i57.23).

docs/architecture/fleet-state.md, "Observed phase" and "Provider mapping".
Each adapter maps its provider's words to a neutral status, and the
observed phase is a function of that status and this look's probe alone,
in the page's precedence: a positive witness of gone first, then a
reclaim, then deleting, failed, booting, off, and active with a complete
reading (`unread` without one); any other answer is `unknown`. Capacity
(idle, ready, full) is a separate field, and only a complete reading of an
active server gives it: every other reading's capacity is `unknown`, never
idle and never free.

Every test drives the real `cassini fleet` CLI against a configuration and
a `CASSINI_FLEET_FAKE` world (tests/fleet_world.py). The fake holds each
server's status in its own provider's words, EC2's with its StateReason
code where one matters, as the real adapters read them.

The questions, and the tests that answer them:

    which phase is each provider word?            the mapping, through fleet status --json
    a Hetzner create that ended in error?         failed, unless running or deleting
    does a reclaim outrank a deletion or a stop?   reclaimed, whatever the row
    is a server being deleted capacity coming?    no: a young one reads deleting, and up creates
    can a run go on a server that is not active?  no: capacity unknown, no free slot
    a terminated EC2 instance?                    gone: no machine, and no room taken
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from tests.fleet_world import IDLE, World, busy, server, top_once

MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)

PERMANENT = """
[[machine]]
name = "worker-a-vm"
max_runs = 3
"""
# Every slot of the permanent machine taken: a request for capacity must
# come from the pools.
FULL_EXAMPLE = {"top_once": top_once(("run", "testing"), ("run", "testing"), ("run", "building"))}

HETZNER = """
[[pool]]
name = "burst"
provider = "hetzner"
max_servers = {max_servers}
runs_per_server = 2
server_types = ["ccx63"]
locations = ["hel1"]
image = "cassini-box"
ssh_keys = ["maintainer"]
archive_root = "/srv/fleet-archive"
"""

SPOT = """
[[pool]]
name = "spot"
provider = "aws"
profile = "cassini-fleet"
region = "eu-central-1"
market = "spot"
max_servers = {max_servers}
runs_per_server = 1
server_types = ["m7a.12xlarge"]
locations = ["eu-central-1a"]
image = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
archive_root = "/srv/fleet-archive"
"""


def _pools(hetzner_max: int = 2, spot_max: int = 2) -> str:
    return PERMANENT + HETZNER.format(max_servers=hetzner_max) + SPOT.format(max_servers=spot_max)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _listed(id_: str, name: str, status: str, *, reason: str | None = None, created: datetime | None = None) -> dict:
    """A server of the Hetzner pool `burst` or the AWS pool `spot`, by its
    name, in `status` (its provider's own word). `reason`: EC2's
    StateReason code."""
    pool = name.rsplit("-", 1)[0]
    raw = server(
        id_,
        name,
        pool=pool,
        provider="aws" if pool == "spot" else None,
        status=status,
        created=created or _now() - HOUR,
    )
    if reason is not None:
        raw["reason"] = reason
    return raw


def _machines(world: World) -> dict[str, dict]:
    return {m["name"]: m for m in world.json("status")["machines"]}


UNREACHABLE = {"unreachable": "ssh: connect to host: Connection timed out"}


@pytest.mark.parametrize(
    ("name", "status", "reason", "reading", "phase", "capacity"),
    [
        # Hetzner Cloud, hcloud 2.27.0 servers/domain.py:84-100.
        ("burst-1", "initializing", None, UNREACHABLE, "booting", "unknown"),
        ("burst-1", "starting", None, IDLE, "booting", "unknown"),
        ("burst-1", "running", None, IDLE, "active", "idle"),
        ("burst-1", "running", None, busy(1), "active", "ready"),
        ("burst-1", "running", None, busy(2), "active", "full"),
        ("burst-1", "running", None, UNREACHABLE, "unread", "unknown"),
        ("burst-1", "off", None, IDLE, "off", "unknown"),
        ("burst-1", "deleting", None, IDLE, "deleting", "unknown"),
        ("burst-1", "stopping", None, IDLE, "unknown", "unknown"),
        ("burst-1", "migrating", None, IDLE, "unknown", "unknown"),
        ("burst-1", "rebuilding", None, IDLE, "unknown", "unknown"),
        ("burst-1", "unknown", None, IDLE, "unknown", "unknown"),
        # AWS EC2, the ec2 model's InstanceStateName and StateReason.
        ("spot-1", "pending", None, UNREACHABLE, "booting", "unknown"),
        ("spot-1", "running", None, IDLE, "active", "idle"),
        ("spot-1", "running", None, busy(1), "active", "full"),
        ("spot-1", "stopping", None, IDLE, "unknown", "unknown"),
        ("spot-1", "stopped", None, IDLE, "off", "unknown"),
        ("spot-1", "stopped", "Client.InstanceInitiatedShutdown", IDLE, "off", "unknown"),
        ("spot-1", "shutting-down", None, IDLE, "deleting", "unknown"),
        # A reclaim outranks a deletion and a power-off (the page's rule 2).
        ("spot-1", "shutting-down", "Server.SpotInstanceTermination", IDLE, "reclaimed", "unknown"),
        ("spot-1", "stopped", "Server.SpotInstanceShutdown", IDLE, "reclaimed", "unknown"),
    ],
)
def test_the_observed_phase_is_the_providers_word_mapped_and_the_probe_in_the_pages_precedence(
    world, name, status, reason, reading, phase, capacity
):
    """Capacity only from a complete reading of an active server: an off,
    deleting, booting, or reclaimed server whose probe answered completely
    still has no capacity and no free slot."""
    world.make(
        _pools(),
        {"worker-a-vm": FULL_EXAMPLE, f"fleet-{name}": reading},
        [_listed("101", name, status, reason=reason)],
    )

    machine = _machines(world)[name]

    assert (machine["phase"], machine["capacity"]) == (phase, capacity), machine
    if capacity == "unknown":
        assert machine["free_slots"] == 0, machine
    # The provider's own word is still what `server.status` shows.
    assert machine["provider_status"] == status, machine


@pytest.mark.parametrize(
    ("status", "reading", "phase"),
    [
        ("initializing", UNREACHABLE, "failed"),
        ("off", UNREACHABLE, "failed"),
        ("unknown", IDLE, "failed"),
        # A server its provider lists running keeps the phase its reading
        # gives, and deleting outranks failed.
        ("running", IDLE, "active"),
        ("running", UNREACHABLE, "unread"),
        ("deleting", IDLE, "deleting"),
    ],
)
def test_a_hetzner_server_whose_create_action_ended_in_error_reads_failed_unless_it_runs_or_is_deleted(
    world, status, reading, phase
):
    """The fake world's `create_action` is read as fleet/hetzner.py reads
    the server's create_server Action over HTTP (tests/test_fleet_hetzner.py,
    cassini-2i57.37), so a world can stand for a create Hetzner failed."""
    raw = _listed("101", "burst-1", status)
    raw["create_action"] = "error"
    world.make(_pools(), {"worker-a-vm": FULL_EXAMPLE, "fleet-burst-1": reading}, [raw])

    machine = _machines(world)["burst-1"]

    assert (machine["phase"], machine["provider_status"]) == (phase, status), machine


@pytest.mark.parametrize(("name", "status"), [("spot-1", "shutting-down"), ("burst-1", "deleting")])
def test_a_young_server_its_provider_is_deleting_is_not_capacity_on_its_way(world, name, status):
    """Read from domain.assess before this bead: any young server never read
    completely counted as provisioning, a server being deleted too, so up
    created nothing for it and a run waited for it until its provisioning
    window ended. It reads deleting now, and up creates a server."""
    world.make(
        _pools(),
        {"worker-a-vm": FULL_EXAMPLE, f"fleet-{name}": UNREACHABLE},
        [_listed("101", name, status, created=_now() - 2 * MINUTE)],
    )

    payload = world.json("up", "--apply")
    assert "provisioning" not in payload["reason"], payload["reason"]
    assert len(world.created()) == 1, payload

    shown = _machines(world)[name]
    assert shown["state"] == "deleting", shown
    assert (shown["phase"], shown["capacity"]) == ("deleting", "unknown"), shown


def test_a_young_booting_server_is_still_capacity_on_its_way(world):
    """The other side of the line: a server its provider is still booting is
    the capacity already asked for, as before, so up creates nothing."""
    world.make(
        _pools(),
        {"worker-a-vm": FULL_EXAMPLE, "fleet-spot-1": UNREACHABLE},
        [_listed("101", "spot-1", "pending", created=_now() - 2 * MINUTE)],
    )

    shown = _machines(world)["spot-1"]
    assert (shown["state"], shown["phase"]) == ("provisioning", "booting"), shown

    payload = world.json("up", "--apply")
    assert "spot-1 already provisioning" in payload["reason"], payload["reason"]
    assert world.created() == []


@pytest.mark.parametrize(("status", "reason"), [("off", None), ("stopped", "Server.SpotInstanceShutdown")])
def test_a_server_its_provider_reports_down_offers_no_slot_even_when_its_probe_answers(world, status, reason):
    """The probe answering is not the provider saying the server runs: a
    powered-off or reclaimed server offers no run slot."""
    name = "burst-1" if status == "off" else "spot-1"
    world.make(
        _pools(),
        {"worker-a-vm": FULL_EXAMPLE, f"fleet-{name}": IDLE},
        [_listed("101", name, status, reason=reason)],
    )

    payload = world.json("status")

    assert payload["free_slots"] == 0, payload["machines"]


@pytest.mark.parametrize("reason", [None, "Server.SpotInstanceTermination"])
def test_an_instance_ec2_lists_terminated_is_gone_takes_no_room_and_is_never_read(world, reason):
    """EC2 keeps a terminated instance listed for a while: the one positive
    witness that it is gone (the page's AWS `gone` row). It is no machine,
    no probe reads it, and it takes no room under max_servers, so a pool
    of one still creates."""
    world.make(
        PERMANENT + SPOT.format(max_servers=1),
        {"worker-a-vm": FULL_EXAMPLE},
        [_listed("101", "spot-1", "terminated", reason=reason)],
    )

    assert "spot-1" not in _machines(world)

    payload = world.json("up", "--apply")
    assert [c["pool"] for c in world.created()] == ["spot"], payload
