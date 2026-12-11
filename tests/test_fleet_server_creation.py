"""A server the fleet creates boots joined to the tailnet, under a name no
earlier server of its pool had, and is reachable by its alias (cassini-9rx5.21).

Every test drives the real `cassini fleet` CLI against a configuration file
and a `CASSINI_FLEET_FAKE` world. The fake records each create in the
world's `created` list, with the user_data the provider was sent and the
Tailscale auth key cut out of it, so a test reads what a live create would
have carried. The ssh configuration is written to a temporary directory
(`CASSINI_FLEET_SSH_CONFIG`), never the owner's own ~/.ssh.

The owner's questions, and the tests that answer them:

    does a new server join the tailnet?          its create carries the pool's rendered cloud-init
    on AWS too?                                  the same, through the AWS pool's provider
    can the key leak?                            not into the world file, the output, or the ssh file
    no key file configured?                      nothing created, and the path or setting named
    a Hetzner pool with no token file?           nothing created, and the setting named
    can I ssh to every server by its alias?      the file lists exactly the listed servers,
                                                 after status, up, reconcile, and kill
    a pool that could not be listed?             its servers keep their aliases
    what do I add to ~/.ssh/config?              the Include line, printed until it is there
    can a new server get an old one's name?      never: past every listed and every deleted number
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone

import pytest

from cassini.fleet.domain import FLEET_USER
from tests import fleet_keys
from tests.fleet_world import IDLE, World, paid_hour_ending, server

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
# The world's key files hold these placeholders (tests/fleet_keys.py):
# neither is a credential.
KEY = fleet_keys.AUTHKEY
PUBKEY = fleet_keys.PUBKEY
TAILNET = "tail0000.ts.net"
UBUNTU_SSM = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _server(
    id_: str,
    name: str,
    pool: str = "burst",
    *,
    provider: str = "hetzner",
    busy_at: datetime,
    created: datetime | None = None,
) -> dict:
    """A server of `pool`, created an hour before it was last busy unless
    `created` says when."""
    return server(id_, name, pool=pool, provider=provider, created=created or busy_at - HOUR, busy_at=busy_at)


def _hetzner(
    world: World, name: str = "burst", *, max_servers: int = 3, key: bool = True, token: bool = True, extra: str = ""
) -> str:
    """The world's own Hetzner pool, one of a list, on ccx63 then ccx53 and
    reached over the tailnet. `key` and `token` False leave its Tailscale
    auth key file and its token file unnamed."""
    unnamed = {"tailscale_authkey_file": None} if not key else {}
    if not token:
        unnamed["token_file"] = None
    return world.pool(
        name,
        table="[[pool]]",
        max_servers=max_servers,
        server_types=("ccx63", "ccx53"),
        tailnet_domain=TAILNET,
        extra=extra,
        **unnamed,
    )


def _aws(world: World, name: str = "spot") -> str:
    return f"""
[[pool]]
name = "{name}"
provider = "aws"
profile = "cassini-fleet"
region = "eu-central-1"
market = "spot"
max_servers = 2
runs_per_server = 1
server_types = ["m7a.12xlarge"]
locations = ["eu-central-1a"]
image = "{UBUNTU_SSM}"
idle_timeout_minutes = 30
archive_root = "{world.tmp / "archive"}"
identity_file = "{world.tmp / "fleet-key"}"
ssh_user = "{FLEET_USER}"
tailscale_authkey_file = "{world.tmp / "authkey"}"
"""


def _number(name: str, pool: str = "burst") -> int:
    match = re.fullmatch(re.escape(pool) + r"-([0-9]+)", name)
    assert match, f"{name!r} is not <pool>-<n>"
    return int(match.group(1))


# --- the create carries the cloud-init ---------------------------------------


@pytest.mark.parametrize("provider", ["hetzner", "aws"])
def test_up_creates_the_server_with_its_pools_rendered_cloud_init(world, provider):
    """Without its cloud-init a server never joins the tailnet, and its
    firewall lets nothing else in: it bills and serves no run. The render
    carries the server's own name as its hostname (its MagicDNS name), the
    pool's runs_per_server as the slot cap, and the fleet key as the only
    authorized key, with no placeholder left."""
    world.make(_hetzner(world) if provider == "hetzner" else _aws(world))

    result = world.ok("up", "--apply")

    [created] = world.created()
    assert created["provider"] == provider
    user_data = created["user_data"]
    assert user_data.startswith("#cloud-config\n")
    assert f"hostname: {created['name']}" in user_data.splitlines()
    runs = 2 if provider == "hetzner" else 1
    assert f"  - echo {runs} > /srv/sa-runs/.slots/.cap" in user_data.splitlines()
    assert PUBKEY in user_data
    assert not re.search(r"__[A-Z_]+__", user_data), "an unrendered placeholder reached the server"
    assert "/etc/cassini-fleet/tailscale-authkey" in user_data
    # The key reached the provider's create and nothing a person or a test reads.
    assert KEY not in world.path.read_text()
    assert KEY not in result.output
    assert KEY not in world.ssh_file.read_text()


def test_a_pool_without_an_auth_key_file_creates_nothing_and_names_the_setting(world):
    """A server created without the key never joins the tailnet and cannot
    be reached, so the create is not asked for at all."""
    world.make(_hetzner(world, key=False), keys=False)

    result = world.cli("up", "--apply")

    assert result.exit_code == 1
    assert "tailscale_authkey_file" in result.output
    assert world.created() == [] and world.listed() == set()


def test_a_hetzner_pool_without_a_token_file_creates_nothing_and_names_the_setting(world):
    """The server's idle guard deletes it with the token once nothing has
    used it past its idle timeout (cassini-9rx5.23). Without one, a server
    whose controller stops bills until someone deletes it by hand, so the
    create is not asked for at all."""
    world.make(_hetzner(world, token=False), keys=False)

    result = world.cli("up", "--apply")

    assert result.exit_code == 1
    assert "token_file" in result.output
    assert world.created() == [] and world.listed() == set()


def test_an_unreadable_auth_key_file_is_named_by_path_and_nothing_is_created(world):
    world.make(_hetzner(world))
    (world.tmp / "authkey").unlink()

    result = world.cli("up", "--apply")

    assert result.exit_code == 1
    assert str(world.tmp / "authkey") in result.output
    assert world.created() == []


# --- the ssh aliases follow the listing ---------------------------------------


def test_status_writes_one_alias_per_listed_server_reached_over_the_tailnet(world):
    now = _now()
    world.make(
        _hetzner(world),
        {"fleet-burst-7": IDLE, "fleet-burst-9": IDLE},
        [_server("107", "burst-7", busy_at=now), _server("109", "burst-9", busy_at=now)],
    )

    world.ok("status")

    aliases = world.aliases()
    assert set(aliases) == {"fleet-burst-7", "fleet-burst-9"}
    seven = aliases["fleet-burst-7"]
    assert seven["HostName"] == f"burst-7.{TAILNET}"
    assert seven["User"] == "sacirunner"
    assert seven["IdentityFile"] == str(world.tmp / "fleet-key")

    # Deleted at the provider between two commands: its alias goes too.
    world.update(servers=[_server("109", "burst-9", busy_at=now)])
    world.ok("status")
    assert set(world.aliases()) == {"fleet-burst-9"}


def test_each_pools_servers_are_reached_the_way_their_own_pool_says(world):
    """Pools are a list (cassini-9rx5.18), and each names its own key and
    tailnet domain. The user is the image's, the one its cloud-init creates
    (cassini-2i57.4), whichever pool a server is in."""
    now = _now()
    world.make(
        _hetzner(world) + _aws(world),
        {},
        [_server("101", "burst-1", busy_at=now), _server("i-1", "spot-1", "spot", provider="aws", busy_at=now)],
    )

    world.ok("status")

    aliases = world.aliases()
    assert (aliases["fleet-burst-1"]["User"], aliases["fleet-burst-1"]["HostName"]) == (
        "sacirunner",
        f"burst-1.{TAILNET}",
    )
    assert (aliases["fleet-spot-1"]["User"], aliases["fleet-spot-1"]["HostName"]) == (FLEET_USER, "spot-1")


def test_up_adds_the_servers_it_created(world):
    """A server is reached by its alias from the moment it exists: the probe
    of the next command, and the run placed on it, ssh to fleet-<name>."""
    now = _now()
    world.make(_hetzner(world), {"fleet-burst-1": IDLE}, [_server("101", "burst-1", busy_at=now)])

    world.ok("up", "--count", "2", "--apply")

    assert {f"fleet-{name}" for name in world.listed()} == set(world.aliases())
    assert len(world.aliases()) == 3


def test_a_dry_run_of_up_adds_nothing(world):
    now = _now()
    world.make(_hetzner(world), {"fleet-burst-1": IDLE}, [_server("101", "burst-1", busy_at=now)])

    world.ok("up", "--count", "2")

    assert set(world.aliases()) == {"fleet-burst-1"}


def test_reconcile_removes_the_servers_it_deleted(world):
    now = _now()
    world.make(
        _hetzner(world),
        {"fleet-burst-1": IDLE, "fleet-burst-2": IDLE},
        [
            # Inside the last minutes of its paid hour, so idle past its
            # timeout it goes now (fleet_world.paid_hour_ending).
            _server("101", "burst-1", busy_at=now - 3 * HOUR, created=paid_hour_ending(now)),
            _server("102", "burst-2", busy_at=now),
        ],
    )

    world.ok("reconcile")
    assert set(world.aliases()) == {"fleet-burst-1", "fleet-burst-2"}

    world.ok("reconcile", "--apply")
    assert world.read()["deleted"] == ["101"]
    assert set(world.aliases()) == {"fleet-burst-2"}


def test_kill_removes_the_server_it_deleted_and_keeps_a_refused_ones(world):
    # burst-1 was last busy 20 minutes ago: a kill refuses a busy-at younger
    # than the 15 minutes a placed run may take to go live (cassini-2i57.9).
    now = _now()
    world.make(
        _hetzner(world),
        {"fleet-burst-1": IDLE, "fleet-burst-2": {"unreachable": "ssh: connect timed out"}},
        [_server("101", "burst-1", busy_at=now - 20 * MINUTE), _server("102", "burst-2", busy_at=now)],
    )

    refused = world.cli("kill", "burst-2")
    assert refused.exit_code == 2
    assert set(world.aliases()) == {"fleet-burst-1", "fleet-burst-2"}

    world.ok("kill", "burst-1")
    assert set(world.aliases()) == {"fleet-burst-2"}


def test_a_pool_that_cannot_be_listed_keeps_its_servers_aliases(world):
    """Its servers still exist, and a run on one of them is still followed
    over its alias. Every other pool's are rewritten from their listing."""
    now = _now()
    world.make(
        _hetzner(world) + _aws(world),
        {},
        [_server("101", "burst-1", busy_at=now), _server("i-1", "spot-1", "spot", provider="aws", busy_at=now)],
    )
    world.ok("status")

    world.update(
        list_errors={"spot": "RequestExpired"},
        servers=[_server("102", "burst-2", busy_at=now), _server("i-1", "spot-1", "spot", provider="aws", busy_at=now)],
    )
    world.cli("status")

    aliases = world.aliases()
    assert set(aliases) == {"fleet-burst-2", "fleet-spot-1"}
    assert aliases["fleet-spot-1"]["User"] == FLEET_USER


def test_the_include_line_is_printed_until_the_ssh_config_has_it(world):
    """The owner adds one line to ~/.ssh/config, once. Until then every
    listing command says which line, on stderr, so --json stays one document."""
    now = _now()
    world.make(_hetzner(world), {"fleet-burst-1": IDLE}, [_server("101", "burst-1", busy_at=now)])

    first = world.cli("status", "--json")
    assert first.exit_code == 0, first.output
    json.loads(first.stdout)
    include = f"Include {world.ssh_file}"
    assert include in first.stderr
    assert first.stderr.count(include) == 1

    # ssh resolves a relative Include against ~/.ssh.
    (world.ssh / "config").write_text("Host *\n  ServerAliveInterval 60\n\ninclude cassini-fleet.conf\n")
    again = world.cli("status")
    assert again.exit_code == 0, again.output
    assert "Include" not in again.stderr


def test_a_fleet_without_a_pool_writes_no_ssh_file(world):
    world.make('[[machine]]\nname = "worker-a-vm"\nmax_runs = 3\n', {"worker-a-vm": IDLE})
    world.ok("status")
    assert not world.ssh_file.exists()


# --- names are never reused -------------------------------------------------


def test_a_deleted_servers_name_is_not_given_to_the_next_server(world):
    """A lingering ephemeral Tailscale node keeps a deleted server's name
    for a while, and a new node under it gets a suffixed MagicDNS name the
    alias does not point at. So no name comes back, even once the pool is
    empty and even straight after the deletion."""
    world.make(_hetzner(world))

    world.ok("up", "--apply")
    [first] = world.listed()
    world.ok("kill", first, "--force", "--no-archive")
    assert world.listed() == set()

    world.ok("up", "--apply")
    [second] = world.listed()

    assert second != first
    assert _number(second) > _number(first)


def test_the_highest_deleted_number_is_not_handed_out_again(world):
    """Counting past the highest LISTED number alone would give a deleted
    highest server's name straight back."""
    world.make(_hetzner(world))
    world.ok("up", "--count", "2", "--apply")
    low, high = sorted(world.listed(), key=_number)
    world.ok("kill", high, "--force", "--no-archive")

    # The low one is still provisioning and counts toward the request.
    world.ok("up", "--count", "2", "--apply")

    names = [c["name"] for c in world.created()]
    assert len(set(names)) == 3
    assert _number(names[-1]) > _number(high)
    assert low in world.listed()


def test_a_new_server_is_numbered_past_every_listed_server(world):
    now = _now()
    world.make(_hetzner(world, max_servers=4), {}, [_server("190", "burst-9999999999", busy_at=now)])

    payload = world.json("up", "--count", "2", "--apply")

    assert [_number(s["name"]) for s in payload["servers"]] == [10000000000, 10000000001]


def test_a_machine_that_never_created_a_server_still_numbers_past_recent_ones(world):
    """example's cron and a laptop's `cassini run` both create servers, and
    neither knows what the other deleted. A number is never below the second
    it is handed out in, so a machine with no record of its own still stays
    past every server created before it (bake names its builders the same
    way, cassini-9rx5.6)."""
    world.make(_hetzner(world))
    before = int(time.time())

    world.ok("up", "--apply")

    [name] = world.listed()
    assert before <= _number(name) <= int(time.time())
    assert len(name) <= 63
