"""One fleet test world (cassini-2i57.8): a configuration file, a fake world file, and the CLI pointed at both.

Every fleet suite drives the real `cassini fleet` and `cassini run` against
a configuration file and a `CASSINI_FLEET_FAKE` world, and reads the world
file to see what a command created, labelled, or deleted, as a live command
would leave them at the provider. The code under test finds both the way a
live command does, through the environment: fleet/context.py's build() reads
the configuration and the variable once per command and chooses every
adapter there (cassini-2i57.5). Nothing here builds a provider, a probe or
an archive.

Before this, the world was copied into five suites as a `World` class, with
thirteen `world` fixtures (the review's DRY-18), so a change to the world
file's format was an edit in up to thirteen files. `World` is the one now,
and tests/conftest.py re-exports its fixture, so a suite asks for `world` by
name. A suite that drives `cassini run` as well builds its harness on it:
tests/test_fleet_routing.py's `Routed` adds the box seams, and
tests/test_fleet_burst.py's `Burst` the launch. The builders are the shapes
the world file and the configuration hold: `top_once` (a machine's
`cassini top --once` reading), `server` (an entry of a provider's listing),
and `pool` (a [pool] table).
"""

from __future__ import annotations

import json
import pathlib
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

import pytest
from typer.testing import CliRunner

from cassini import main, srccache
from cassini.fleet import bake
from tests import fleet_cassini, fleet_keys, fleet_salesagent
from tests.fleet_salesagent import Salesagent

# --- a machine's reading -----------------------------------------------------


def top_once(
    *runs: tuple[str, str] | tuple[str, str, str],
    cores: int = 40,
    total: float = 196.0,
    used: float = 60.0,
    error: str | None = None,
    reachable: str = "yes",
    poll_complete: str = "yes",
) -> dict:
    """A `cassini top --once` payload, with the keys cassini.top.as_json
    writes: a 40-core box with `total` GB of memory, `used` of it in use. A
    run is (kind, phase) or (kind, phase, id). `error`, `reachable` and
    `poll_complete` are the reading's own verdict on itself."""
    return {
        "ts": 0,
        "error": error,
        "reachable": reachable,
        "poll_complete": poll_complete,
        "container_census": 0,
        "capacity_error": None,
        "host": {
            "name": "x",
            "source": "REMOTE_TEST_HOST",
            "cores": cores,
            "load1": 12.0,
            "load5": 10.0,
            "mem_total_gb": total,
            "mem_used_gb": used,
            "psi_cpu": None,
        },
        "runs": [
            {"id": run[2] if len(run) > 2 else f"sa-other{i}", "kind": run[0], "phase": run[1], "age_s": 60}
            for i, run in enumerate(runs)
        ],
    }


def busy(n: int) -> dict:
    """A machine's world entry: `n` full runs testing."""
    return {"top_once": top_once(*[("run", "testing")] * n)}


IDLE = {"top_once": top_once()}
BUSY = busy(1)

# A permanent machine that reads completely, for a test of a rule that
# deletes a server on an incomplete reading: in a look where every machine
# reads incomplete the controller itself is suspect, and nothing is deleted
# on one (cassini-2i57.9). WITNESS goes before the configuration's [pool]
# table, and WITNESS_READS among the world's machines.
WITNESS = '\n[[machine]]\nname = "worker-a-vm"\nmax_runs = 3\n'
WITNESS_READS = {"worker-a-vm": IDLE}


# --- what a command's JSON says came of a mutation ---------------------------


def code(row: Mapping[str, Any]) -> str | None:
    """The code of a row's `outcome` (fleet/outcome.py's Code: `done`,
    `kept`, `failed`, ...), or None when nothing was done (cassini-2i57.13)."""
    outcome = row["outcome"]
    return outcome["code"] if outcome is not None else None


def why(row: Mapping[str, Any]) -> str | None:
    """What a row's `outcome` says came of it, in words, or None."""
    outcome = row["outcome"]
    return outcome["why"] if outcome is not None else None


# --- a provider's listing ----------------------------------------------------

# When a server was created, for a test whose rules do not read it.
CREATED = "2026-11-22T09:00:00+00:00"


def paid_hour_ending(when: datetime, hours: int = 5, *, after: timedelta = timedelta(minutes=6)) -> datetime:
    """A creation time about `hours` hours before `when` whose paid hour ends
    `after` it, six minutes by default (cassini-2i57.62).

    Hetzner bills every started hour of a server, counted from its creation,
    and reconcile deletes an idle one only inside the last eight minutes of
    its paid hour (policy.idle_goes_at). A test of the idle rule that is not
    about billing creates its Hetzner server here, so that a look at `when`,
    or an idle timeout that passes then, falls inside those minutes, with six
    to spare for the test's own commands. tests/test_fleet_idle_paid_hour.py
    tests the billing itself."""
    return when - timedelta(hours=hours) + after


def stamp(when: datetime) -> str:
    """A cassini.busy-at or cassini.seen-at label's value: whole Unix seconds."""
    return str(int(when.timestamp()))


def server(
    id_: str,
    name: str,
    *,
    created: datetime | str = CREATED,
    pool: str = "burst",
    fleet: str = "ephemeral",
    provider: str | None = None,
    busy_at: datetime | str | None = None,
    seen_at: datetime | str | None = None,
    status: str = "running",
    **labels: str,
) -> dict:
    """An entry of a provider's listing, as FakeProvider reads it: a server
    of `pool` in `status`, labelled `cassini.fleet=<fleet>`, with a busy-at
    and a seen-at stamp when given (a datetime, or the label's raw text) and
    any other `labels`. `provider` is the provider that holds it, written
    only when given (the fake's default is Hetzner); an AWS server is an
    m7a.12xlarge in eu-central-1a, any other a ccx63 in hel1."""
    tags = {"cassini.fleet": fleet, "cassini.pool": pool}
    if busy_at is not None:
        tags["cassini.busy-at"] = busy_at if isinstance(busy_at, str) else stamp(busy_at)
    if seen_at is not None:
        tags["cassini.seen-at"] = seen_at if isinstance(seen_at, str) else stamp(seen_at)
    aws = provider == "aws"
    raw: dict[str, Any] = {
        "id": id_,
        "name": name,
        "server_type": "m7a.12xlarge" if aws else "ccx63",
        "location": "eu-central-1a" if aws else "hel1",
        "status": status,
        "created_at": created if isinstance(created, str) else created.isoformat(),
        "labels": {**tags, **labels},
    }
    if provider is not None:
        raw["provider"] = provider
    return raw


def condemned(server_id: str, *, created: datetime | str = CREATED, name: str = "burst-1", pool: str = "burst"):
    """What an adapter's delete_server takes (ports.Condemned), for a test
    of the adapter alone (tests/test_fleet_aws.py, tests/test_fleet_hetzner.py).

    Only fleet/gate.py mints one in production, after it has read the server
    again (cassini-2i57.9). An adapter test has no gate in front of it, so
    it takes the token the gate keeps; every fleet-level deletion test goes
    through the gate itself, by the CLI."""
    from cassini.fleet import gate
    from cassini.fleet.domain import CloudServer

    when = created if isinstance(created, datetime) else datetime.fromisoformat(created)
    record = CloudServer(id=server_id, name=name, server_type="x", location="x", status="running", created_at=when)
    return gate._Condemned(record, pool, "an adapter test", gate._MINTED)


# --- the configuration -------------------------------------------------------

# Where a pool's results are copied before a deletion (cassini-9rx5.5); the
# fake archive copies nothing, so the path need not exist.
ARCHIVE = "/srv/fleet-archive"


def _toml(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml(item) for item in value) + "]"
    return json.dumps(str(value))


def pool(
    max_servers: int = 3,
    idle: int | None = 120,
    unreachable: int | None = 60,
    provision: int | None = 15,
    archive: str | pathlib.Path | None = ARCHIVE,
    *,
    name: str = "burst",
    table: str = "[pool]",
    runs_per_server: int = 2,
    server_types: Iterable[str] = ("ccx63", "ccx53"),
    locations: Iterable[str] = ("hel1", "fsn1"),
    image: str = "cassini-box",
    ssh_keys: Iterable[str] | None = ("maintainer",),
    extra: str = "",
    **settings: object,
) -> str:
    """A Hetzner [pool] table (`table="[[pool]]"` for one of a list): its
    idle, unreachable and provisioning timeouts in minutes, and its
    archive_root. `settings` adds any other key, in order. A setting given
    None is left out, and `extra` is appended as written."""
    named: dict[str, object] = {
        "name": name,
        "max_servers": max_servers,
        "runs_per_server": runs_per_server,
        "server_types": tuple(server_types),
        "locations": tuple(locations),
        "image": image,
        "ssh_keys": None if ssh_keys is None else tuple(ssh_keys),
        "idle_timeout_minutes": idle,
        "unreachable_timeout_minutes": unreachable,
        "provision_timeout_minutes": provision,
        "archive_root": archive,
    }
    if clash := sorted(set(named) & set(settings)):
        # One of the two would silently win; name the parameter instead.
        raise TypeError(f"pool(): give {clash} through its own parameter, not as a setting")
    values = {**named, **settings}
    lines = [f"{key} = {_toml(value)}" for key, value in values.items() if value is not None]
    return "\n" + table + "\n" + "".join(line + "\n" for line in lines) + (extra + "\n" if extra else "")


# --- the fleet's ssh configuration -------------------------------------------


def ssh_hosts(text: str) -> dict[str, dict[str, str]]:
    """Each `Host` block's options, keyed by alias, the way ssh reads them:
    comments and blank lines skipped."""
    hosts: dict[str, dict[str, str]] = {}
    current: dict[str, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition(" ")
        if key == "Host":
            current = hosts.setdefault(value.strip(), {})
        else:
            assert current is not None, f"option outside a Host block: {raw!r}"
            current[key] = value.strip()
    return hosts


# --- the world ---------------------------------------------------------------


class World:
    """A configuration and a fake world on disk, the key files a create
    reads, the fleet's own ssh file, the repository a bake pre-builds
    (salesagent()), and the CLI pointed at all of them."""

    def __init__(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp_path
        self.config = tmp_path / "fleet.toml"
        self.path = tmp_path / "world.json"
        # The placeholder key files a create renders into a server's
        # cloud-init (tests/fleet_keys.py), in the test's own directory.
        self.keys = fleet_keys.write_placeholders(tmp_path)
        # The fleet's ssh configuration and the server numbers it hands
        # out, where a test can read them.
        self.ssh = tmp_path / "ssh"
        self.ssh_file = self.ssh / "cassini-fleet.conf"
        monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(self.config))
        monkeypatch.setenv("CASSINI_FLEET_FAKE", str(self.path))
        monkeypatch.setenv("CASSINI_FLEET_SSH_CONFIG", str(self.ssh_file))
        monkeypatch.setenv("CASSINI_FLEET_SERVER_NUMBERS", str(tmp_path / "server-numbers"))
        # The controller's transition journal (cassini-2i57.23), where a
        # test reads the lines a command appended (journal()).
        self.journal_file = tmp_path / "fleet-journal.jsonl"
        monkeypatch.setenv("CASSINI_FLEET_JOURNAL", str(self.journal_file))
        # The fake world advances one status per listing, so a bake's polls
        # need no pause between them.
        monkeypatch.setattr(bake, "_POLL_S", 0.0)
        # The bake's source (cassini-2i57.17): git reads the repository the
        # profile names from the local stand-in salesagent() makes
        # (tests/fleet_salesagent.py), never from GitHub, and finds nothing
        # there until a test makes it. The bake's record of the attempts that
        # failed goes under the test's own state directory.
        self.remote = tmp_path / "remote"
        self._salesagent: Salesagent | None = None
        for key, value in fleet_salesagent.route(self.remote / "salesagent").items():
            monkeypatch.setenv(key, value)
        # The bake's supervisor source (cassini-2i57.19): cassini's own
        # repository, read through the same source cache a launch's
        # fingerprint check reads (srccache.py), so that cache's remote is
        # the local stand-in tests/fleet_cassini.py copies in, never
        # GitHub: every bake here resolves a supervisor from it.
        self.cassini = fleet_cassini.Cassini(self.remote)
        monkeypatch.setattr(srccache, "REMOTE_URL", str(self.cassini.path))
        self.state = tmp_path / "state"
        monkeypatch.setenv("XDG_STATE_HOME", str(self.state))
        self.monkeypatch = monkeypatch

    def salesagent(self) -> Salesagent:
        """The stand-in for the repository the bake's profile names, made
        on the first call: what every `cassini fleet bake` here resolves its
        source from."""
        if self._salesagent is None:
            self._salesagent = Salesagent(self.remote)
        return self._salesagent

    def use_profile(self, text: str) -> pathlib.Path:
        """Name a profile of `text` in $CASSINI_PROFILE, the explicit
        profile the bake reads before the shipped ones."""
        path = self.tmp / "profile.toml"
        path.write_text(text)
        self.monkeypatch.setenv("CASSINI_PROFILE", str(path))
        return path

    def pool(self, name: str = "burst", **settings: Any) -> str:
        """A Hetzner [pool] table that names this world's own key files and
        archive directory, so a create or a bake renders its cloud-init
        from them: cpx62 then ccx53, in hel1 or fsn1, behind the
        fleet-deny-in firewall. `settings` as `pool()` takes them."""
        own: dict[str, Any] = {
            "server_types": ("cpx62", "ccx53"),
            "firewalls": ("fleet-deny-in",),
            "identity_file": self.tmp / "fleet-key",
            "tailscale_authkey_file": self.tmp / "authkey",
            "token_file": self.tmp / "hcloud-token",
            "archive": self.tmp / "archive",
        }
        return pool(name=name, **{**own, **settings})

    def make(
        self,
        config: str | None = None,
        machines: Mapping[str, Any] | None = None,
        servers: Iterable[dict] = (),
        *,
        images: Iterable[dict] = (),
        keys: bool = True,
        **extra: Any,
    ) -> World:
        """Write `config` (this world's own pool when None) and a world of
        `machines`, each machine's reading by its ssh alias, `servers` and
        `images`, the provider's listings, and `extra`, the fake's other
        knobs.

        Every pool table `config` holds names the placeholder key files it
        does not name itself (fleet_keys.with_cloud_init_keys). `keys=False`
        writes `config` as given, for a pool that names no key on purpose."""
        text = self.pool() if config is None else config
        self.config.write_text(fleet_keys.with_cloud_init_keys(text, self.keys) if keys else text)
        world = {"machines": dict(machines or {}), "servers": list(servers), "images": list(images), **extra}
        self.path.write_text(json.dumps(world))
        return self

    def read(self) -> dict:
        return json.loads(self.path.read_text())

    def update(self, **changes: Any) -> None:
        """Change the world between commands, as the provider would."""
        self.path.write_text(json.dumps({**self.read(), **changes}))

    def servers(self) -> dict[str, dict]:
        """The provider's listing, by server name."""
        return {s["name"]: s for s in self.read()["servers"]}

    def listed(self) -> set[str]:
        return set(self.servers())

    def created(self) -> list[dict]:
        """Each create the provider was asked for, in order."""
        return self.read().get("created", [])

    def deleted(self) -> list[str]:
        """The id of each server the provider deleted, in order."""
        return self.read().get("deleted", [])

    def journal(self) -> list[dict]:
        """Every line the fleet's journal holds, oldest first."""
        if not self.journal_file.exists():
            return []
        return [json.loads(line) for line in self.journal_file.read_text().splitlines()]

    def seed_journal(self, *lines: dict) -> None:
        """Lines a controller journalled before this test's commands."""
        with self.journal_file.open("a") as handle:
            handle.writelines(json.dumps(line) + "\n" for line in lines)

    def images(self) -> dict[str, dict]:
        return {i["id"]: i for i in self.read().get("images", [])}

    def aliases(self) -> dict[str, dict[str, str]]:
        """The fleet ssh file's Host blocks as they stand now."""
        return ssh_hosts(self.ssh_file.read_text())

    def cli(self, *args: str):
        return CliRunner().invoke(main.app, ["fleet", *args])

    def ok(self, *args: str):
        result = self.cli(*args)
        assert result.exit_code == 0, result.output
        return result

    def json(self, *args: str) -> dict:
        result = self.cli(*args, "--json")
        assert result.exception is None or isinstance(result.exception, SystemExit), result.output
        return json.loads(result.stdout)


@pytest.fixture
def world(tmp_path, monkeypatch) -> World:
    return World(tmp_path, monkeypatch)
