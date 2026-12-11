"""An ordered list of pools: Hetzner first, then AWS spot, then AWS on-demand (cassini-9rx5.18).

Every test but the configuration ones drives the real `cassini fleet` CLI
against a configuration file and a `CASSINI_FLEET_FAKE` world. The fake
builds one provider per pool, of the pool's own provider kind: a server it
creates records which provider and market made it, and a provider lists only
the servers of its own kind. So a test can tell a server Hetzner created
from one AWS did, exactly as the two accounts would hold them.

The world's knobs for one pool, by pool name: `no_capacity` (every create
is OutOfCapacity), `create_errors` (every create is a ProviderError with
that reason), and `list_errors` (the listing fails with that reason).

The questions the owner asks of the fleet, and the tests that answer them:

    where does a new server go?                       the first pool with stock
    Hetzner out of stock?                             AWS spot
    and AWS spot out of capacity too?                 AWS on-demand
    a pool that refuses for another reason?           the next pool
    a pool already at max_servers?                    the next pool
    a pool the fleet cannot list?                     never created in, said so
    nobody has capacity?                              exit 1, nothing created
    which servers exist?                              status lists every pool's
    which go away?                                    reconcile, by each pool's own timeouts
    does an old single [pool] still work?             it loads as a one-element list
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from tests.fleet_world import BUSY, IDLE, World, code, server, top_once, why

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
UBUNTU_SSM = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"


FULL_EXAMPLE = {"top_once": top_once(("run", "testing"), ("run", "testing"), ("run", "building"))}

PERMANENT = """
[[machine]]
name = "worker-a-vm"
max_runs = 3
"""

HETZNER = """
[[pool]]
name = "burst"
provider = "hetzner"
# token_file, and the cloud-init key files: placeholders in the test's own
# directory (tests/fleet_keys.py), never the owner's ~/.config/cassini.
max_servers = {max_servers}
runs_per_server = 2
server_types = ["ccx63"]
locations = ["hel1"]
image = "cassini-box"
ssh_keys = ["maintainer"]
idle_timeout_minutes = 120
archive_root = "/srv/fleet-archive"
"""

AWS = """
[[pool]]
name = "{name}"
provider = "aws"
profile = "cassini-fleet"
region = "eu-central-1"
market = "{market}"
max_servers = 2
runs_per_server = 1
server_types = ["m7a.12xlarge", "c7a.24xlarge"]
locations = ["eu-central-1a", "eu-central-1b"]
image = "{image}"
root_volume_gb = 600
root_throughput_mibps = 500
root_iops = 6000
idle_timeout_minutes = 30
archive_root = "/srv/fleet-archive"
"""


def _pools(hetzner_max: int = 2) -> str:
    """Hetzner first, then AWS spot, then AWS on-demand: the owner's order."""
    return (
        HETZNER.format(max_servers=hetzner_max)
        + AWS.format(name="spot", market="spot", image=UBUNTU_SSM)
        + AWS.format(name="ondemand", market="on-demand", image=UBUNTU_SSM)
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _pool_of(name: str) -> str:
    """The pool a `<pool>-<n>` server name is in. Which n is the naming's
    business (tests/test_fleet_server_creation.py)."""
    pool, _, n = name.rpartition("-")
    assert n.isdigit(), f"{name!r} is not <pool>-<n>"
    return pool


def _named(pool: str, text: str) -> bool:
    """Whether `text` names a server of `pool`."""
    return re.search(rf"\b{re.escape(pool)}-[0-9]+\b", text) is not None


def _made(world: World) -> list[tuple[str, str, str | None]]:
    """(pool, provider, market) of every server the fleet created, in order,
    the pool read off the server's name."""
    return [(_pool_of(c["name"]), c["provider"], c.get("market")) for c in world.created()]


# --- scale-up: the pools in order ---------------------------------------------


def test_up_creates_on_hetzner_when_hetzner_has_stock(world):
    world.make(PERMANENT + _pools(), {"worker-a-vm": FULL_EXAMPLE})
    result = world.cli("up", "--apply")
    assert result.exit_code == 0, result.output
    assert _made(world) == [("burst", "hetzner", None)]
    assert _named("burst", result.stdout)


def test_up_with_hetzner_out_of_stock_creates_on_aws_spot(world):
    """Hetzner's every (type, location) pair refused for stock: the next
    pool, AWS spot, takes the request. The refusal is reported, and the
    command succeeds, because a server was created."""
    world.make(PERMANENT + _pools(), {"worker-a-vm": FULL_EXAMPLE}, out_of_stock=[["ccx63", "hel1"]])
    payload = world.json("up", "--apply")
    assert [(_pool_of(s["name"]), s["pool"], s["outcome"]["reason"] or code(s)) for s in payload["servers"]] == [
        ("burst", "burst", "out-of-capacity"),
        ("spot", "spot", "done"),
    ]
    assert _made(world) == [("spot", "aws", "spot")]
    created = world.created()[0]
    assert (created["server_type"], created["location"], created["image"]) == (
        "m7a.12xlarge",
        "eu-central-1a",
        UBUNTU_SSM,
    )
    assert (created["labels"]["cassini.fleet"], created["labels"]["cassini.pool"]) == ("ephemeral", "spot")

    world.make(PERMANENT + _pools(), {"worker-a-vm": FULL_EXAMPLE}, out_of_stock=[["ccx63", "hel1"]])
    text = world.cli("up", "--apply")
    assert text.exit_code == 0, text.output
    assert "out of capacity" in text.stdout.lower() and _named("spot", text.stdout)


def test_up_with_spot_out_of_capacity_too_creates_on_demand(world):
    world.make(
        PERMANENT + _pools(),
        {"worker-a-vm": FULL_EXAMPLE},
        out_of_stock=[["ccx63", "hel1"]],
        no_capacity=["spot"],
    )
    result = world.cli("up", "--apply")
    assert result.exit_code == 0, result.output
    assert _made(world) == [("ondemand", "aws", "on-demand")]


def test_a_pool_refusing_for_another_reason_gives_way_to_the_next(world):
    """Not stock: a quota, a bad token, an API outage. The owner's rule is
    the same: the next pool."""
    world.make(PERMANENT + _pools(), {"worker-a-vm": FULL_EXAMPLE}, create_errors={"burst": "server limit reached"})
    payload = world.json("up", "--apply")
    assert [(_pool_of(s["name"]), code(s)) for s in payload["servers"]] == [
        ("burst", "failed"),
        ("spot", "done"),
    ]
    assert "server limit reached" in why(payload["servers"][0])
    assert _made(world) == [("spot", "aws", "spot")]


def test_a_name_already_taken_at_the_provider_is_refused_and_the_request_moves_on(world, tmp_path):
    """Hetzner refuses a server name in use (`uniqueness_error`), and the
    AWS adapter refuses one live there; so does the fake (cassini-2i57.9,
    the review's TQ-09). The fleet's next name for burst is taken by a
    server outside the fleet's listing: the create is refused, reported,
    and the next pool takes the request."""
    numbers = tmp_path / "server-numbers"
    numbers.mkdir(exist_ok=True)
    (numbers / "burst").write_text("9999999998\n")
    taken = server("901", "burst-9999999999", fleet="hand-made", provider="hetzner", created=_now() - HOUR)
    world.make(PERMANENT + _pools(), {"worker-a-vm": FULL_EXAMPLE}, [taken])

    payload = world.json("up", "--apply")

    assert [(s["name"], code(s)) for s in payload["servers"]][0] == ("burst-9999999999", "failed")
    assert "burst-9999999999" in why(payload["servers"][0])
    assert [_pool_of(s["name"]) for s in payload["servers"]] == ["burst", "spot"]
    assert _made(world) == [("spot", "aws", "spot")]
    assert [s["name"] for s in world.read()["servers"]].count("burst-9999999999") == 1


def test_a_pool_at_max_servers_is_passed_over(world):
    now = _now()
    world.make(
        PERMANENT + _pools(hetzner_max=1),
        {
            "worker-a-vm": FULL_EXAMPLE,
            "fleet-burst-1": {"top_once": top_once(("run", "testing"), ("run", "testing"))},
        },
        [server("101", "burst-1", pool="burst", provider="hetzner", created=now - HOUR)],
    )
    payload = world.json("up", "--apply")
    assert [_pool_of(s["name"]) for s in payload["servers"]] == ["spot"]
    assert "max_servers" in payload["reason"]
    assert _made(world) == [("spot", "aws", "spot")]


def test_a_count_fills_the_pools_in_order(world):
    world.make(PERMANENT + _pools(hetzner_max=2), {"worker-a-vm": IDLE})
    payload = world.json("up", "--count", "3", "--apply")
    assert [(_pool_of(s["name"]), code(s)) for s in payload["servers"]] == [
        ("burst", "done"),
        ("burst", "done"),
        ("spot", "done"),
    ]
    assert _made(world) == [("burst", "hetzner", None), ("burst", "hetzner", None), ("spot", "aws", "spot")]


def test_a_refused_pool_is_tried_once_per_command_not_once_per_server(world):
    """Out of stock for the first server means out of stock for the second:
    the command moves on rather than asking Hetzner again."""
    world.make(PERMANENT + _pools(), {"worker-a-vm": IDLE}, out_of_stock=[["ccx63", "hel1"]])
    payload = world.json("up", "--count", "2", "--apply")
    assert [(_pool_of(s["name"]), s["outcome"]["reason"] or code(s)) for s in payload["servers"]] == [
        ("burst", "out-of-capacity"),
        ("spot", "done"),
        ("spot", "done"),
    ]


def test_a_dry_run_names_the_first_pool_and_creates_nothing(world):
    world.make(PERMANENT + _pools(), {"worker-a-vm": FULL_EXAMPLE})
    result = world.cli("up")
    assert result.exit_code == 0, result.output
    assert _named("burst", result.stdout) and "dry run" in result.stdout
    assert world.created() == []


def test_when_every_pool_refuses_nothing_is_created_and_up_exits_1(world):
    world.make(
        PERMANENT + _pools(),
        {"worker-a-vm": FULL_EXAMPLE},
        out_of_stock=[["ccx63", "hel1"]],
        no_capacity=["spot", "ondemand"],
    )
    result = world.cli("up", "--apply")
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), "a refusal escaped as a traceback"
    assert world.created() == []
    payload = world.json("up", "--apply")
    assert [_pool_of(s["name"]) for s in payload["servers"]] == ["burst", "spot", "ondemand"]
    assert all(s["outcome"]["reason"] == "out-of-capacity" for s in payload["servers"])


def test_an_unlisted_pool_is_never_created_in_and_is_named(world):
    """The fleet does not know how many servers an unlisted pool holds, so
    it cannot tell whether one more is under max_servers: it moves on."""
    world.make(PERMANENT + _pools(), {"worker-a-vm": FULL_EXAMPLE}, list_errors={"burst": "HTTP 503 from the API"})
    payload = world.json("up", "--apply")
    assert [_pool_of(s["name"]) for s in payload["servers"]] == ["spot"]
    assert "burst" in payload["reason"] and "HTTP 503" in payload["reason"]
    assert {p["name"]: p["error"] for p in payload["pools"] if p["error"]} == {
        "burst": "ProviderError: HTTP 503 from the API"
    }
    assert _made(world) == [("spot", "aws", "spot")]


def test_a_provisioning_server_in_any_pool_counts_toward_the_request(world):
    """A spot server on its way is capacity already asked for: no second
    server is created on Hetzner for the same need."""
    now = _now()
    world.make(
        PERMANENT + _pools(),
        {"worker-a-vm": FULL_EXAMPLE},
        [server("i-0abc0001", "spot-1", pool="spot", provider="aws", created=now - 2 * MINUTE)],
    )
    payload = world.json("up", "--apply")
    assert payload["servers"] == [] and "spot-1" in payload["reason"] and "provisioning" in payload["reason"]
    assert world.created() == []


# --- status and reconcile: every pool ---------------------------------------


def test_status_lists_the_servers_of_every_pool_each_sized_by_its_own(world):
    now = _now()
    world.make(
        PERMANENT + _pools(),
        {"worker-a-vm": IDLE, "fleet-burst-1": BUSY, "fleet-spot-1": IDLE, "fleet-ondemand-1": IDLE},
        [
            server("101", "burst-1", pool="burst", provider="hetzner", created=now - HOUR),
            server("i-0abc0001", "spot-1", pool="spot", provider="aws", created=now - HOUR),
            server("i-0abc0002", "ondemand-1", pool="ondemand", provider="aws", created=now - HOUR),
        ],
    )
    payload = world.json("status")
    machines = {m["name"]: m for m in payload["machines"]}
    assert set(machines) == {"worker-a-vm", "burst-1", "spot-1", "ondemand-1"}
    assert [(machines[n]["pool"], machines[n]["max_runs"]) for n in ("burst-1", "spot-1", "ondemand-1")] == [
        ("burst", 2),
        ("spot", 1),
        ("ondemand", 1),
    ]
    assert machines["worker-a-vm"]["pool"] is None
    assert [(p["name"], p["provider"], p.get("market")) for p in payload["pools"]] == [
        ("burst", "hetzner", None),
        ("spot", "aws", "spot"),
        ("ondemand", "aws", "on-demand"),
    ]
    # The first pool, the one tried first.
    assert payload["pools"][0]["name"] == "burst"
    assert payload["free_slots"] == 3 + 1 + 1 + 1

    table = world.cli("status")
    assert table.exit_code == 0, table.output
    for name in ("burst-1", "spot-1", "ondemand-1"):
        assert name in table.stdout


def test_a_reading_of_the_fleet_hands_out_no_mapping_one_caller_can_change_for_all(world):
    """cassini-2i57.4 (PP-07): every server of a pool starts from the pool's
    `env` table, and every reading carries each server's labels. Frozen
    records that shared one mutable dict let one caller's change reach every
    machine of the pool, and the first set() over servers raised TypeError.
    Each mapping a reading hands out refuses a write, and a server or a
    machine can be put in a set."""
    from cassini.fleet import service

    now = _now()
    world.make(
        HETZNER.format(max_servers=2) + "env = { E2E_WORKERS = 2 }\n",
        {"fleet-burst-1": IDLE, "fleet-burst-2": IDLE},
        [
            server("101", "burst-1", pool="burst", provider="hetzner", created=now - HOUR),
            server("102", "burst-2", pool="burst", provider="hetzner", created=now - HOUR),
        ],
    )

    fleet = service.status()

    machines = [view.machine for view in fleet.machines]
    assert [dict(m.env) for m in machines] == [{"E2E_WORKERS": "2"}, {"E2E_WORKERS": "2"}]
    for mapping in (machines[0].env, fleet.pools[0].env, machines[0].server.labels):  # type: ignore[union-attr]
        with pytest.raises(TypeError):
            mapping["E2E_WORKERS"] = "64"  # type: ignore[index]
    assert dict(machines[1].env) == {"E2E_WORKERS": "2"}
    assert len({m.server for m in machines}) == 2 and len(set(machines)) == 2


def test_status_with_one_pool_unlisted_reports_the_others(world):
    now = _now()
    world.make(
        PERMANENT + _pools(),
        {"worker-a-vm": IDLE, "fleet-spot-1": IDLE},
        [
            server("101", "burst-1", pool="burst", provider="hetzner", created=now - HOUR),
            server("i-0abc0001", "spot-1", pool="spot", provider="aws", created=now - HOUR),
        ],
        list_errors={"burst": "HTTP 503 from the API"},
    )
    payload = world.json("status")
    assert {m["name"] for m in payload["machines"]} == {"worker-a-vm", "spot-1"}
    errors = {p["name"]: p["error"] for p in payload["pools"]}
    assert errors["spot"] is None and "HTTP 503" in errors["burst"]
    table = world.cli("status")
    assert "burst" in table.stdout and "not listed" in table.stdout


def test_reconcile_deletes_idle_servers_in_every_pool_by_each_pools_own_timeout(world):
    """Idle for an hour: past the AWS pools' 30 minutes, inside Hetzner's two
    hours. Each server is deleted through its own provider."""
    now = _now()
    world.make(
        PERMANENT + _pools(),
        {"worker-a-vm": IDLE, "fleet-burst-1": IDLE, "fleet-spot-1": IDLE, "fleet-ondemand-1": IDLE},
        [
            server("101", "burst-1", pool="burst", provider="hetzner", created=now - 5 * HOUR, busy_at=now - HOUR),
            server("i-0abc0001", "spot-1", pool="spot", provider="aws", created=now - 5 * HOUR, busy_at=now - HOUR),
            server(
                "i-0abc0002", "ondemand-1", pool="ondemand", provider="aws", created=now - 5 * HOUR, busy_at=now - HOUR
            ),
        ],
    )
    dry = world.json("reconcile")
    actions = {d["name"]: (d["pool"], d["verdict"]["action"]) for d in dry["decisions"]}
    assert actions == {
        "worker-a-vm": (None, "keep"),
        "burst-1": ("burst", "keep"),
        "spot-1": ("spot", "delete"),
        "ondemand-1": ("ondemand", "delete"),
    }
    assert world.deleted() == []

    applied = world.cli("reconcile", "--apply")
    assert applied.exit_code == 0, applied.output
    assert sorted(world.deleted()) == ["i-0abc0001", "i-0abc0002"]
    assert [s["name"] for s in world.read()["servers"]] == ["burst-1"]


def test_reconcile_stamps_busy_servers_in_every_pool(world):
    now = _now()
    world.make(
        _pools(),
        {"fleet-burst-1": BUSY, "fleet-spot-1": BUSY},
        [
            server("101", "burst-1", pool="burst", provider="hetzner", created=now - HOUR, busy_at=now - HOUR),
            server("i-0abc0001", "spot-1", pool="spot", provider="aws", created=now - HOUR, busy_at=now - HOUR),
        ],
    )
    assert world.cli("reconcile", "--apply").exit_code == 0
    for raw in world.read()["servers"]:
        assert abs(int(raw["labels"]["cassini.busy-at"]) - now.timestamp()) <= 60, raw["name"]


def test_reconcile_with_one_pool_unlisted_still_acts_on_the_others(world):
    """An unlisted pool's servers are unknown, so nothing is decided for
    them; a listed pool's idle server is still deleted. The command exits 1
    and names the pool it could not list."""
    now = _now()
    world.make(
        _pools(),
        {"fleet-burst-1": IDLE, "fleet-spot-1": IDLE},
        [
            server("101", "burst-1", pool="burst", provider="hetzner", created=now - 9 * HOUR, busy_at=now - 9 * HOUR),
            server("i-0abc0001", "spot-1", pool="spot", provider="aws", created=now - 9 * HOUR, busy_at=now - 9 * HOUR),
        ],
        list_errors={"burst": "HTTP 503 from the API"},
    )
    result = world.cli("reconcile", "--apply")
    assert result.exit_code == 1
    assert "burst" in result.output and "not listed" in result.output
    assert world.deleted() == ["i-0abc0001"]
    payload = world.json("reconcile")
    errors = {p["name"]: p["error"] for p in payload["pools"]}
    assert errors["burst"] is not None and errors["spot"] is None


def test_kill_deletes_an_aws_server_through_the_aws_provider(world):
    now = _now()
    world.make(
        _pools(),
        {"fleet-spot-1": IDLE},
        [server("i-0abc0001", "spot-1", pool="spot", provider="aws", created=now - HOUR)],
    )
    result = world.cli("kill", "spot-1")
    assert result.exit_code == 0, result.output
    assert world.deleted() == ["i-0abc0001"]


# --- configuration --------------------------------------------------------------


SINGLE = """
name = "burst"
max_servers = 3
runs_per_server = 2
server_types = ["ccx63"]
locations = ["hel1"]
image = "cassini-box"
archive_root = "/srv/fleet-archive"
"""


def test_a_single_pool_table_loads_as_a_one_element_list(world):
    """The format every fleet.toml was written in before pools were a list:
    a Hetzner pool, the same as one [[pool]] entry."""
    world.make(PERMANENT + "[pool]" + SINGLE, {"worker-a-vm": IDLE})
    single = world.json("status")
    world.make(PERMANENT + "[[pool]]" + SINGLE, {"worker-a-vm": IDLE})
    listed = world.json("status")
    assert single["pools"] == listed["pools"]
    assert [(p["name"], p["provider"]) for p in single["pools"]] == [("burst", "hetzner")]
    assert single["pools"][0]["name"] == "burst"


@pytest.mark.parametrize(
    "config, complaint",
    [
        ("[[pool]]" + SINGLE + "[[pool]]" + SINGLE, "pool `burst` is declared twice"),
        ("[[pool]]" + SINGLE + 'provider = "gcp"\n', "provider"),
        (AWS.format(name="spot", market="spot", image="x").replace('market = "spot"\n', ""), "market"),
        (AWS.format(name="spot", market="reserved", image="x"), "market"),
        (AWS.format(name="spot", market="spot", image="x").replace('profile = "cassini-fleet"\n', ""), "profile"),
        (AWS.format(name="spot", market="spot", image="x") + 'ssh_keys = ["maintainer"]\n', "ssh_keys"),
        (AWS.format(name="spot", market="spot", image="x") + 'firewalls = ["deny"]\n', "firewalls"),
        (AWS.format(name="spot", market="spot", image="x") + 'token_file = "~/t"\n', "token_file"),
        ("[[pool]]" + SINGLE + 'market = "spot"\n', "market"),
        ("[[pool]]" + SINGLE + 'profile = "cassini-fleet"\n', "profile"),
        (AWS.format(name="spot", market="spot", image="x").replace("root_iops = 6000", "root_iops = 0"), "root_iops"),
        ("[[pool]]" + SINGLE + 'token_file = ""\n', "token_file"),
        ("[[pool]]" + SINGLE + 'token = "hcloud-PLACEHOLDER"\n', "unknown key(s) token"),
        (
            AWS.format(name="spot", market="spot", image="x") + 'aws_secret_access_key = "PLACEHOLDER"\n',
            "unknown key(s) aws_secret_access_key",
        ),
        ("pool = 3\n", "pool"),
    ],
    ids=[
        "duplicate-name",
        "unknown-provider",
        "aws-without-market",
        "aws-unknown-market",
        "aws-without-profile",
        "aws-with-ssh-keys",
        "aws-with-firewalls",
        "aws-with-token-file",
        "hetzner-with-market",
        "hetzner-with-profile",
        "zero-iops",
        "empty-token-file",
        "inline-hetzner-token",
        "inline-aws-secret",
        "pool-not-a-table",
    ],
)
def test_an_invalid_pool_list_is_refused_by_name(world, config, complaint):
    """A secret written inline is an unknown key: the configuration names
    where a credential lives (a file, a profile), never holds it."""
    world.make(PERMANENT + config, {"worker-a-vm": IDLE})
    result = world.cli("status")
    assert result.exit_code == 2, result.output
    assert complaint in result.stderr
    assert "PLACEHOLDER" not in result.output
