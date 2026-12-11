"""`cassini fleet status`: what an agent sees about every machine (cassini-9rx5.1).

Every test drives the real CLI. A configuration file names the machines, and
`CASSINI_FLEET_FAKE` names a world file holding the `cassini top --once`
reading each machine returns, so the service, the domain, and the parser
under test are the ones a live command uses.

The questions an agent asks, and the tests that answer them:

    how many full runs can I place right now?      free slots
    which machines are out of reach?               unreachable, never idle
    what is running where?                         live runs only, slices shown
    is my configuration wrong?                     refused by name
"""

from __future__ import annotations

import json
import os
import pathlib

import pytest
from typer.testing import CliRunner

from cassini import main, model, top
from cassini.fleet.probe import parse_top_once
from tests.fleet_world import WITNESS, WITNESS_READS, pool, server, top_once


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    """Write a configuration and a fake world, point cassini at both, and
    return a runner for `cassini fleet status`."""

    def make(config: str, world: dict | None = None):
        cfg = tmp_path / "fleet.toml"
        cfg.write_text(config)
        monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))
        world_file = tmp_path / "world.json"
        world_file.write_text(json.dumps({"machines": world or {}}))
        monkeypatch.setenv("CASSINI_FLEET_FAKE", str(world_file))

        def run(*args: str):
            return CliRunner().invoke(main.app, ["fleet", "status", *args])

        return run

    return make


TWO_MACHINES = """
[[machine]]
name = "worker-a-vm"
max_runs = 3

[[machine]]
name = "worker-vm"
max_runs = 1
"""


def _machines(result) -> dict[str, dict]:
    assert result.exit_code == 0, result.output
    return {m["name"]: m for m in json.loads(result.stdout)["machines"]}


def test_free_slots_count_only_live_full_runs(fleet):
    """A finished run's residue and a slice take no run slot. Counting
    residue would hold a slot for a run that uses no CPU; counting a slice
    would refuse a full run on a box with room for it."""
    run = fleet(
        TWO_MACHINES,
        {
            "worker-a-vm": {
                "top_once": top_once(("run", "testing"), ("run", "failed"), ("run", "idle"), ("test", "testing"))
            },
            "worker-vm": {"top_once": top_once(cores=16, total=74.0, used=4.0)},
        },
    )
    machines = _machines(run("--json"))
    example_b = machines["worker-a-vm"]
    assert (example_b["state"], example_b["full_runs"], example_b["free_slots"]) == ("ready", 1, 2)
    assert sorted((r["kind"], r["phase"]) for r in example_b["live_runs"]) == [("run", "testing"), ("test", "testing")]
    assert (machines["worker-vm"]["state"], machines["worker-vm"]["free_slots"]) == ("idle", 1)
    assert json.loads(run("--json").stdout)["free_slots"] == 3


def test_a_machine_at_max_runs_is_full(fleet):
    run = fleet(
        TWO_MACHINES,
        {
            "worker-a-vm": {"top_once": top_once(("run", "testing"), ("run", "provisioning"), ("run", "building"))},
            "worker-vm": {"top_once": top_once(("run", "testing"))},
        },
    )
    machines = _machines(run("--json"))
    assert {name: (m["state"], m["free_slots"]) for name, m in machines.items()} == {
        "worker-a-vm": ("full", 0),
        "worker-vm": ("full", 0),
    }


@pytest.mark.parametrize(
    "entry, reason",
    [
        ({"unreachable": "ssh: connect timed out"}, "ssh: connect timed out"),
        ({"top_once": top_once(error="could not reach the box", reachable="unknown")}, "could not reach the box"),
        ({"top_once": top_once(poll_complete="no")}, "poll complete: no"),
    ],
    ids=["ssh-fails", "box-unreachable", "partial-poll"],
)
def test_an_incomplete_reading_offers_no_capacity_and_is_never_idle(fleet, entry, reason):
    """Free capacity and idleness both need the whole run list. A partial
    poll that happened to miss every run must not read as an empty box, or
    placement sends a run to a full machine and the reaper deletes a busy
    one."""
    run = fleet(TWO_MACHINES, {"worker-a-vm": entry, "worker-vm": {"top_once": top_once()}})
    example_b = _machines(run("--json"))["worker-a-vm"]
    assert (example_b["state"], example_b["free_slots"], example_b["live_runs"]) == ("unreachable", 0, [])
    assert reason in example_b["error"]


def test_the_table_names_every_machine_and_the_total(fleet):
    run = fleet(
        TWO_MACHINES,
        {
            "worker-a-vm": {"top_once": top_once(("run", "testing"), ("test", "testing"))},
            "worker-vm": {"unreachable": "timed out"},
        },
    )
    result = run()
    assert result.exit_code == 0, result.output
    assert "worker-a-vm" in result.stdout and "worker-vm" in result.stdout
    assert "1/3 +1 slice" in result.stdout
    assert "free run slots: 2" in result.stdout


def test_no_configuration_says_where_it_looked(tmp_path, monkeypatch):
    missing = tmp_path / "nope.toml"
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(missing))
    result = CliRunner().invoke(main.app, ["fleet", "status"])
    assert result.exit_code == 2
    assert str(missing) in result.stderr


@pytest.mark.parametrize(
    "config, complaint",
    [
        ('[[machine]]\nname = "a"\nmax_run = 3\n', "unknown key(s) max_run"),
        ('[[machine]]\nname = "a"\nmax_runs = 1\n[[machine]]\nname = "a"\nmax_runs = 2\n', "declared twice"),
        ('[[machine]]\nname = "a"\nmax_runs = -1\n', "whole number"),
        ('[[machine]]\nname = "a"\nmax_runs = true\n', "whole number"),
        ("[[machine]]\nmax_runs = 1\n", "non-empty `name`"),
        ("pools = 3\n", "unknown key(s) pools"),
        ("[[machine]\n", "not valid TOML"),
    ],
    ids=["misspelled-key", "duplicate", "negative", "bool", "no-name", "unknown-top-level", "bad-toml"],
)
def test_an_invalid_configuration_is_refused_by_name(fleet, config, complaint):
    """A typo that fell back to a default would place runs on a machine
    nobody sized, so the command refuses and says which line is wrong."""
    result = fleet(config)()
    assert result.exit_code == 2
    assert complaint in result.stderr


@pytest.mark.parametrize(
    "config, where, key",
    [
        ('[[machine]]\nname = ""\nmax_runs = 1\n', "machine #1", "name"),
        ('[[machine]]\nname = "a"\nmax_runs = 1\nssh_alias = " "\n', "machine `a`", "ssh_alias"),
        (pool(image=""), "[pool]", "image"),
        (pool(archive=""), "[pool]", "archive_root"),
        (pool(name=" "), "[pool]", "name"),
    ],
    ids=["machine-name", "ssh-alias", "image", "archive-root", "pool-name"],
)
def test_every_empty_text_setting_is_refused_in_the_same_words(fleet, config, where, key):
    """The review's DRY-21 (cassini-2i57.11): one check of a text setting,
    so a machine's name and ssh_alias, and a pool's name, image and
    archive_root, are refused alike, naming the key."""
    result = fleet(config)()
    assert result.exit_code == 2, result.output
    assert f"{where} needs a non-empty `{key}`" in result.stderr, result.stderr


@pytest.mark.parametrize(
    "key, setting",
    [
        ("idle_timeout_minutes", "idle"),
        ("unreachable_timeout_minutes", "unreachable"),
        ("provision_timeout_minutes", "provision"),
    ],
)
def test_a_pool_timeout_longer_than_a_day_is_refused_naming_the_key_and_the_file(fleet, tmp_path, key, setting):
    """cassini-2i57.62: past a day a timeout is a typo, and one no datetime
    can add to a server's creation would stop every look of the fleet; a
    day itself is taken."""
    refused = fleet(pool(**{setting: 24 * 60 + 1}))()
    assert refused.exit_code == 2, refused.output
    said = " ".join(refused.stderr.split())
    assert str(tmp_path / "fleet.toml") in said and f"`{key}`" in said and "24 hours" in said, said

    taken = fleet(pool(**{setting: 24 * 60}))()
    assert taken.exit_code == 0, taken.output


def test_the_parser_reads_what_top_once_writes():
    """The probe's parser against cassini.top.as_json itself, so a renamed
    host or verdict key fails here instead of reading every machine as
    unreachable."""
    host = top.HostStats(cores=40, load1=30.0, load5=25.0, mem_total_gb=196.0, mem_used_gb=116.0, psi_cpu=None)
    status = model.PollStatus(
        reachable=model.Reading.YES,
        poll_complete=model.Reading.YES,
        container_census=0,
        observed_at=model.DaemonTime(info={"SystemTime": "2026-11-22T10:00:00.000000000Z"}),
        runs={},
    )
    obs = parse_top_once(top.as_json(host, status))
    assert (obs.complete, obs.cores, obs.mem_available_gb, obs.error) == (True, 40, 80.0, None)

    unknown = model.PollStatus(
        reachable=model.Reading.UNKNOWN,
        poll_complete=model.Reading.UNKNOWN,
        container_census=-1,
        observed_at=model.UNKNOWN_DAEMON_TIME,
        runs={},
    )
    assert parse_top_once(top.as_json(top._UNREACHABLE_HOST, unknown)).complete is False


POOL = """
[pool]
name = "burst"
max_servers = 2
runs_per_server = 2
server_types = ["ccx63"]
locations = ["hel1"]
image = "cassini-box"
provision_timeout_minutes = 15
archive_root = "/srv/fleet-archive"
"""


def test_temporary_servers_come_from_the_provider_listing(fleet):
    """The provider's labels are the inventory: a server the pool's label
    selector matches is in the fleet, and a server without the fleet label is
    not, whoever created it."""
    run = fleet(
        TWO_MACHINES + POOL,
        {
            "worker-a-vm": {"top_once": top_once()},
            "worker-vm": {"top_once": top_once()},
            "fleet-burst-1": {"top_once": top_once(("run", "testing"))},
        },
    )
    world = json.loads((pathlib.Path(os.environ["CASSINI_FLEET_FAKE"])).read_text())
    world["servers"] = [
        server("101", "burst-1", created="2026-11-22T09:00:00+00:00"),
        server("102", "dolt-backup", created="2026-01-01T00:00:00+00:00", fleet="none", pool="none"),
    ]
    pathlib.Path(os.environ["CASSINI_FLEET_FAKE"]).write_text(json.dumps(world))
    payload = json.loads(run("--json").stdout)
    machines = {m["name"]: m for m in payload["machines"]}
    assert set(machines) == {"worker-a-vm", "worker-vm", "burst-1"}
    burst = machines["burst-1"]
    assert (burst["kind"], burst["ssh_alias"], burst["state"], burst["free_slots"]) == (
        "ephemeral",
        "fleet-burst-1",
        "ready",
        1,
    )
    assert burst["server_id"] == "101"
    assert payload["pools"][0]["name"] == "burst" and payload["pools"][0]["error"] is None
    assert payload["free_slots"] == 3 + 1 + 1


def test_an_unreadable_new_server_is_provisioning_and_an_old_one_unreachable(fleet):
    """Within its provisioning grace an unreadable server is capacity on its
    way; past it, the same reading means something is wrong."""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    run = fleet(POOL, {})
    world_path = pathlib.Path(os.environ["CASSINI_FLEET_FAKE"])
    world = json.loads(world_path.read_text())
    world["servers"] = [
        server("201", "burst-new", created=(now - timedelta(minutes=2)).isoformat()),
        server("202", "burst-old", created=(now - timedelta(minutes=40)).isoformat()),
    ]
    world_path.write_text(json.dumps(world))
    machines = _machines(run("--json"))
    assert (machines["burst-new"]["state"], machines["burst-old"]["state"]) == ("provisioning", "unreachable")
    assert machines["burst-new"]["free_slots"] == 0


def test_a_server_seen_once_then_unreadable_is_unreachable_inside_its_first_minutes(fleet):
    """A complete reading stamps cassini.seen-at, so the server has booted:
    unreadable afterwards it is unreachable, not on its way, even inside the
    provisioning timeout after its creation. Reconcile times it by the
    unreachable clock for the same reason; status says what reconcile does."""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    seen = str(int((now - timedelta(minutes=1)).timestamp()))
    run = fleet(POOL, {})
    world_path = pathlib.Path(os.environ["CASSINI_FLEET_FAKE"])
    world = json.loads(world_path.read_text())
    world["servers"] = [
        server("203", "burst-seen", created=(now - timedelta(minutes=5)).isoformat(), **{"cassini.seen-at": seen}),
        server("204", "burst-garbled", created=(now - timedelta(minutes=5)).isoformat(), **{"cassini.seen-at": "soon"}),
        server("205", "burst-unseen", created=(now - timedelta(minutes=5)).isoformat()),
    ]
    world_path.write_text(json.dumps(world))
    machines = _machines(run("--json"))
    assert (machines["burst-seen"]["state"], machines["burst-seen"]["free_slots"]) == ("unreachable", 0)
    # Any seen-at, readable or not, says a complete reading once happened.
    assert machines["burst-garbled"]["state"] == "unreachable"
    assert machines["burst-unseen"]["state"] == "provisioning"


def test_status_shows_provisioning_exactly_where_reconcile_times_a_server_by_its_provisioning_rule(fleet):
    """Two commands read the same snapshot: status's state and reconcile's
    rule must agree on which unreadable servers are still provisioning, for
    every mix of age and seen-at, or an agent sees one story and the cron
    deletes by another."""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    recent = str(int((now - timedelta(minutes=1)).timestamp()))
    # A permanent machine reads beside them, so the controller is not
    # suspect and reconcile times them by their own rules (cassini-2i57.9).
    run = fleet(WITNESS + POOL, WITNESS_READS)
    world_path = pathlib.Path(os.environ["CASSINI_FLEET_FAKE"])
    world = json.loads(world_path.read_text())
    servers = []
    for age in (2, 14, 16, 40):
        created = (now - timedelta(minutes=age)).isoformat()
        servers.append(server(f"{age}0", f"burst-{age}-unseen", created=created))
        servers.append(server(f"{age}1", f"burst-{age}-seen", created=created, **{"cassini.seen-at": recent}))
        servers.append(server(f"{age}2", f"burst-{age}-garbled", created=created, **{"cassini.seen-at": "x"}))
    world["servers"] = servers
    world_path.write_text(json.dumps(world))

    states = {name: m["state"] for name, m in _machines(run("--json")).items()}
    reconciled = CliRunner().invoke(main.app, ["fleet", "reconcile", "--json"])
    assert reconciled.exit_code == 0, reconciled.output
    rules = {d["name"]: d["verdict"]["rule"] for d in json.loads(reconciled.stdout)["decisions"]}
    shown = {name for name, state in states.items() if state == "provisioning"}
    timed = {name for name, rule in rules.items() if rule == "provisioning"}
    # Past the 15-minute grace, reconcile deletes a never-seen server by the
    # provisioning rule while status shows it unreachable: the rule names the
    # clock, the state names what it can do now. Inside the grace they agree.
    inside_grace = {name for name in timed if name.split("-")[1] in ("2", "14")}
    assert shown == inside_grace == {"burst-2-unseen", "burst-14-unseen"}
    assert timed == {f"burst-{age}-unseen" for age in (2, 14, 16, 40)}


@pytest.mark.parametrize(
    "pool, complaint",
    [
        (POOL.replace('image = "cassini-box"\n', ""), "missing image"),
        (POOL.replace("runs_per_server = 2", "runs_per_server = 0"), "runs_per_server"),
        (POOL.replace('server_types = ["ccx63"]', "server_types = []"), "at least one"),
        (POOL + "idle_timeout = 3\n", "unknown key(s) idle_timeout"),
        (POOL + 'ssh_user = ""\n', "`ssh_user`"),
        (POOL + 'ssh_user = "other"\n', "`ssh_user`"),
        (POOL + "identity_file = 3\n", "`identity_file`"),
        (POOL + 'tailnet_domain = " "\n', "`tailnet_domain`"),
        (POOL + "tailscale_authkey_file = []\n", "`tailscale_authkey_file`"),
        (POOL + 'tailscale_authkey = "tskey-auth-PLACEHOLDER"\n', "unknown key(s) tailscale_authkey"),
        (POOL.replace('archive_root = "/srv/fleet-archive"\n', ""), "missing archive_root"),
        (POOL.replace('name = "burst"', 'name = "Burst"'), "`name`"),
        (POOL.replace('name = "burst"', 'name = "burst.eu"'), "`name`"),
        (POOL.replace('name = "burst"', 'name = "burst-"'), "`name`"),
        (POOL.replace('name = "burst"', f'name = "{"b" * 53}"'), "`name`"),
    ],
    ids=[
        "no-image",
        "zero-runs",
        "no-types",
        "misspelled-timeout",
        "empty-user",
        "another-user",
        "identity-not-a-string",
        "blank-domain",
        "key-file-not-a-string",
        "inline-key",
        "no-archive-root",
        "uppercase-name",
        "dotted-name",
        "hyphen-ending-name",
        "name-too-long",
    ],
)
def test_an_invalid_pool_is_refused_by_name(fleet, pool, complaint):
    """A key written inline instead of a key file is refused as an unknown
    key: the configuration names where the credential lives, never holds it."""
    result = fleet(TWO_MACHINES + pool)()
    assert result.exit_code == 2
    assert complaint in result.stderr
    assert "tskey-auth-PLACEHOLDER" not in result.output


def test_an_ssh_user_other_than_the_images_is_refused_naming_the_key_and_the_user(fleet):
    """cassini-2i57.4 (CON-17): the server's cloud-init creates one user and
    writes the fleet's keys to that user's home, so a pool reached as anyone
    else gives servers nobody can log in to. The user is a fact of the
    image: `cassini fleet status` refuses another by its key and says which
    user the image has."""
    from cassini.fleet.domain import FLEET_USER

    result = fleet(TWO_MACHINES + POOL + 'ssh_user = "other"\n')()

    assert result.exit_code == 2, result.output
    assert "`ssh_user`" in result.stderr and "'other'" in result.stderr and FLEET_USER in result.stderr


@pytest.mark.parametrize("name", ["b" * 52, "burst-2", "9burst"], ids=["longest", "inner-hyphen", "leading-digit"])
def test_a_pool_name_that_makes_a_valid_server_name_is_accepted(fleet, name):
    """The longest name accepted still leaves `<name>-<n>` one 63-character
    label; hyphens inside and a leading digit are DNS label characters."""
    result = fleet(TWO_MACHINES + POOL.replace('name = "burst"', f'name = "{name}"'))("--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["pools"][0]["name"] == name


TAILNET_POOL = (
    POOL
    + """ssh_user = "sacirunner"
identity_file = "~/.ssh/cassini-fleet"
tailnet_domain = "tail0000.ts.net"
tailscale_authkey_file = "~/.config/tailscale-fleet-authkey"
"""
)


def test_a_pool_names_how_to_reach_its_servers_over_the_tailnet(tmp_path, monkeypatch):
    """The ssh user, the key, the tailnet domain the generated aliases point
    at, and the file holding the auth key cloud-init joins with. Reading the
    configuration never reads the key file: status works without it."""
    from cassini.fleet import config

    cfg = tmp_path / "fleet.toml"
    cfg.write_text(TAILNET_POOL)
    loaded = config.load(cfg)
    assert loaded is not None
    [pool] = loaded.pools
    assert (pool.ssh_user, pool.identity_file, pool.tailnet_domain, pool.tailscale_authkey_file) == (
        "sacirunner",
        "~/.ssh/cassini-fleet",
        "tail0000.ts.net",
        "~/.config/tailscale-fleet-authkey",
    )

    cfg.write_text(POOL)
    bare = config.load(cfg)
    assert bare is not None
    [bare_pool] = bare.pools
    # The shipped cloud-init's user and key; no tailnet domain, no key file.
    assert (bare_pool.ssh_user, bare_pool.identity_file) == ("sacirunner", "~/.ssh/cassini-fleet")
    assert (bare_pool.tailnet_domain, bare_pool.tailscale_authkey_file) == (None, None)
