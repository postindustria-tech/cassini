"""The generated SSH configuration for temporary servers (cassini-9rx5.3, cassini-9rx5.11).

A temporary server is reached as `fleet-<name>`. `sshconfig.write()` turns the
provider's listing into `~/.ssh/cassini-fleet.conf`, which the owner pulls in
once with an `Include` line. The tests read the file the way an operator
would, block by block.

A fleet server is reachable only over the tailnet: its Hetzner firewall lets
no TCP in, so its public address refuses ssh. Every Host therefore points at
the server's MagicDNS name, which its cloud-init joined Tailscale under.

The questions, and the tests that answer them:

    can I reach every server by its alias?       one Host per server, its tailnet name, user, and key
    no tailnet domain configured?                the bare name, for MagicDNS's search domain
    will ssh refuse a new or recycled server?    a host key alias per server incarnation
    will every remote call open a session?       one multiplexed master per incarnation (cassini-wzp6)
    can a reader ever see half a file?           written atomically, private
    what do I add to ~/.ssh/config?              the Include line, naming the file
    is it there already?                         every Include form ssh reads counts
"""

from __future__ import annotations

import os
import stat
from datetime import datetime, timezone

import pytest

from cassini.fleet.domain import CloudServer, Pool

TAILNET = "tail0000.ts.net"


def _server(name: str, ipv4: str | None = "203.0.113.10", id_: str = "101") -> CloudServer:
    return CloudServer(
        id=id_,
        name=name,
        server_type="ccx63",
        location="hel1",
        status="running",
        created_at=datetime(2026, 11, 22, 9, 0, tzinfo=timezone.utc),
        labels={"cassini.fleet": "ephemeral"},
        ipv4=ipv4,
    )


def _hosts(text: str) -> dict[str, dict[str, str]]:
    """Each `Host` block's options, keyed by alias. Comments and blank lines
    are skipped, the way ssh reads them."""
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


def _pool(
    user: str = "sacirunner", identity_file: str = "~/.ssh/cassini-fleet", tailnet_domain=TAILNET, name: str = "burst"
) -> Pool:
    """One pool, reached as `user` with `identity_file` over `tailnet_domain`."""
    return Pool(
        name=name,
        max_servers=3,
        runs_per_server=2,
        server_types=("ccx63",),
        locations=("hel1",),
        image="cassini-box",
        ssh_user=user,
        identity_file=identity_file,
        tailnet_domain=tailnet_domain,
    )


@pytest.fixture
def write(tmp_path):
    from cassini.fleet import sshconfig

    path = tmp_path / "ssh" / "cassini-fleet.conf"

    def run(servers, **kwargs):
        return sshconfig.write([(_pool(**kwargs), servers)], path=path)

    return run


def test_one_host_per_server_with_its_tailnet_name_user_and_key(write):
    """The alias is `fleet-<name>`, the name the fleet hands REMOTE_TEST_HOST,
    and it points at the server's MagicDNS name, never its public address.
    Entries come out sorted so a rewrite with the same listing is identical."""
    result = write([_server("burst-2", "203.0.113.20", "102"), _server("burst-1", "203.0.113.10", "101")])

    text = result.path.read_text()
    hosts = _hosts(text)
    assert list(hosts) == ["fleet-burst-1", "fleet-burst-2"]
    one = hosts["fleet-burst-1"]
    assert one["HostName"] == f"burst-1.{TAILNET}"
    assert "203.0.113.10" not in text
    assert one["User"] == "sacirunner"
    assert one["IdentityFile"] == "~/.ssh/cassini-fleet"
    # Offer the named key, not every key the agent holds: a server allows a
    # handful of attempts and then drops the connection.
    assert one["IdentitiesOnly"] == "yes"
    assert result.hosts == ("fleet-burst-1", "fleet-burst-2")
    assert (
        write([_server("burst-1", "203.0.113.10", "101"), _server("burst-2", "203.0.113.20", "102")]).path.read_text()
        == text
    )


def test_without_a_tailnet_domain_the_host_is_the_bare_name(write):
    """MagicDNS adds the tailnet to the client's search domains, so the bare
    node name resolves on a client that accepts tailnet DNS."""
    hosts = _hosts(write([_server("burst-1")], tailnet_domain=None).path.read_text())
    assert hosts["fleet-burst-1"]["HostName"] == "burst-1"


def test_a_server_without_a_public_address_still_gets_its_host(write):
    """The tailnet name does not depend on the public address. A server
    Hetzner has not given one yet is reached the moment it joins the tailnet;
    until then the probe reads it as provisioning."""
    result = write([_server("burst-1"), _server("burst-3", None, "103")])
    hosts = _hosts(result.path.read_text())
    assert hosts["fleet-burst-3"]["HostName"] == f"burst-3.{TAILNET}"
    assert result.hosts == ("fleet-burst-1", "fleet-burst-3")


def test_a_new_or_recycled_server_never_meets_an_old_host_key(write):
    """cassini's ssh calls are non-interactive, so an unknown host key must be
    accepted, and a server must never be checked against another server's
    key, even one that had its name (the fleet hands out no name twice, but
    the file does not rely on that)."""
    first = _hosts(write([_server("burst-1", id_="101")]).path.read_text())["fleet-burst-1"]
    again = _hosts(write([_server("burst-1", id_="205")]).path.read_text())["fleet-burst-1"]

    assert first["StrictHostKeyChecking"] == "accept-new"
    assert first["HostKeyAlias"] != again["HostKeyAlias"]
    assert "101" in first["HostKeyAlias"] and "205" in again["HostKeyAlias"]
    # Fleet keys stay out of the owner's own known_hosts.
    assert first["UserKnownHostsFile"] == "~/.ssh/cassini-fleet.known_hosts"


def test_every_remote_call_reuses_one_connection_per_server(write):
    """docs/box-provisioning-checklist.md section 6, cassini-wzp6: without a
    multiplexed master each cassini remote call opens a new ssh session, and
    with lingering enabled on the server each one sticks in logind until the
    user's keyring quota runs out. The master's socket is keyed by the
    server's id, so a recycled name never rides a master to a deleted server,
    and by the user, so a changed user never rides one either."""
    first = _hosts(write([_server("burst-1", id_="101")]).path.read_text())["fleet-burst-1"]
    again = _hosts(write([_server("burst-1", id_="205")]).path.read_text())["fleet-burst-1"]

    assert first["ControlMaster"] == "auto"
    assert first["ControlPersist"] == "10m"
    assert (first["ServerAliveInterval"], first["ServerAliveCountMax"]) == ("30", "3")
    assert "%r" in first["ControlPath"] and "101" in first["ControlPath"]
    assert first["ControlPath"] != again["ControlPath"]


def test_an_empty_fleet_leaves_no_stale_host(write):
    """The file mirrors the listing. A deleted server's alias must go with it."""
    write([_server("burst-1")])
    result = write([])
    assert _hosts(result.path.read_text()) == {}


class TestAnotherConfigurationsPoolsAreKept:
    """cassini-mkhr: one file serves every fleet configuration on the machine,
    and a fleet command lists only the pools of the configuration it read
    (CASSINI_FLEET_CONFIG, or ~/.config/cassini/fleet.toml). A command run
    with a configuration of one pool rewrote the file with that pool alone,
    so a placed run's alias in another pool vanished between its placement
    and its first ssh, and the run died with 'Could not resolve hostname'.
    A write replaces the pools it lists and keeps every other pool's hosts."""

    def test_a_listing_of_other_pools_keeps_this_pools_hosts(self, tmp_path):
        from cassini.fleet import sshconfig

        path = tmp_path / "ssh" / "cassini-fleet.conf"
        sshconfig.write(
            [(_pool(name="spot"), [_server("spot-1")]), (_pool(name="burst"), [_server("burst-1")])], path=path
        )
        result = sshconfig.write([(_pool(name="guardhz"), [_server("guardhz-1")])], path=path)
        assert set(_hosts(path.read_text())) == {"fleet-spot-1", "fleet-burst-1", "fleet-guardhz-1"}
        assert set(result.hosts) == {"fleet-spot-1", "fleet-burst-1", "fleet-guardhz-1"}

    def test_a_pool_the_listing_names_is_still_replaced_whole(self, tmp_path):
        from cassini.fleet import sshconfig

        path = tmp_path / "ssh" / "cassini-fleet.conf"
        sshconfig.write([(_pool(name="spot"), [_server("spot-1")])], path=path)
        sshconfig.write([(_pool(name="guardhz"), [_server("guardhz-1")])], path=path)
        sshconfig.write([(_pool(name="spot"), [_server("spot-2")])], path=path)
        assert set(_hosts(path.read_text())) == {"fleet-spot-2", "fleet-guardhz-1"}
        sshconfig.write([(_pool(name="spot"), [])], path=path)
        assert set(_hosts(path.read_text())) == {"fleet-guardhz-1"}


def test_the_file_is_replaced_atomically_and_kept_private(write, tmp_path):
    """A reader (ssh, mid-reconcile) sees the old file or the new one, never
    half of either. The file holds host names and key paths: owner-only."""
    result = write([_server("burst-1")])
    write([_server("burst-2", "203.0.113.20", "102")])

    assert stat.S_IMODE(result.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(result.path.parent.stat().st_mode) == 0o700
    # No temporary file is left; the lock beside the file (cassini-mkhr) is
    # owner-only too.
    assert sorted(p.name for p in result.path.parent.iterdir()) == [".cassini-fleet.conf.lock", "cassini-fleet.conf"]
    assert stat.S_IMODE((result.path.parent / ".cassini-fleet.conf.lock").stat().st_mode) == 0o600
    assert list(_hosts(result.path.read_text())) == ["fleet-burst-2"]


@pytest.mark.parametrize(
    "server, kwargs",
    [
        (_server("burst 1"), {}),
        (_server("burst-1\nHost *"), {}),
        (_server("burst.1"), {}),
        (_server("burst-1"), {"user": "root\nProxyCommand evil"}),
        (_server("burst-1"), {"identity_file": "/keys/a\nHost *"}),
        (_server("burst-1"), {"tailnet_domain": "tail0000.ts.net\nHost *"}),
        (_server("burst-1"), {"tailnet_domain": ".tail0000.ts.net"}),
        (_server("burst-1"), {"tailnet_domain": ""}),
    ],
    ids=["space", "newline", "dotted-name", "user", "identity", "domain-newline", "domain-dot", "domain-empty"],
)
def test_a_value_that_would_break_the_file_is_refused_and_the_old_file_kept(write, server, kwargs):
    """Every value lands in a file ssh parses. One that could end a line or
    start a new option is refused, and the file already there stays. A dotted
    server name is refused too: MagicDNS names a node with one label, so
    `burst.1.<tailnet>` would point at nothing."""
    good = write([_server("burst-0", id_="100")])
    before = good.path.read_text()
    with pytest.raises(ValueError):
        write([server], **kwargs)
    assert good.path.read_text() == before


def test_a_key_path_with_a_space_is_quoted(write):
    result = write([_server("burst-1")], identity_file="/Users/me/My Keys/fleet")
    assert 'IdentityFile "/Users/me/My Keys/fleet"' in result.path.read_text()


def test_the_include_line_names_the_file(write):
    """The owner adds this one line to ~/.ssh/config, once."""
    result = write([])
    assert result.include_line == f"Include {result.path}"


def test_the_default_file_is_cassini_fleet_conf_under_the_users_ssh_directory(tmp_path, monkeypatch):
    from cassini.fleet import sshconfig

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CASSINI_FLEET_SSH_CONFIG")
    result = sshconfig.write([(_pool(user="root", identity_file="~/.ssh/id_ed25519"), [_server("burst-1")])])
    assert result.path == tmp_path / ".ssh" / "cassini-fleet.conf"
    assert os.path.isfile(result.path)


@pytest.mark.parametrize(
    "line, included",
    [
        ("Include {path}", True),
        ("include cassini-fleet.conf", True),
        ("Include=cassini-fleet.conf", True),
        ('Include "{path}"', True),
        ("Include ~/other.conf {dir}/*.conf  # the fleet", True),
        ("Include other.conf", False),
        ("# Include {path}", False),
        ("Host fleet-*", False),
    ],
    ids=["absolute", "relative", "equals", "quoted", "glob-second", "other-file", "commented", "no-include"],
)
def test_whether_the_ssh_config_already_includes_the_file(write, line, included):
    """Relative Include paths are read against ~/.ssh, the directory the
    client configuration sits in; a commented-out line includes nothing."""
    first = write([])
    config = first.path.parent / "config"
    config.write_text(
        "Host *\n    ServerAliveInterval 60\n" + line.format(path=first.path, dir=first.path.parent) + "\n"
    )
    assert write([]).included is included


def test_active_builder_survives_worker_refresh_until_its_exact_deletion(tmp_path, monkeypatch):
    """The actual bake writer must survive the next ordinary reconcile tick."""
    from dataclasses import replace

    from cassini.fleet import bake, inventory, service, sshconfig

    path = tmp_path / "ssh" / "cassini-fleet.conf"
    monkeypatch.setenv(sshconfig.PATH_ENV, str(path))
    pool = _pool()
    builder = replace(
        _server("bake-burst-123", id_="901"), labels={"cassini.fleet": "builder", "cassini.pool": "burst"}
    )

    class Provider:
        def list_servers(self, selector):
            return []

    alias = bake._builder_alias(Provider(), pool, builder)
    worker = replace(_server("burst-1"), labels={"cassini.fleet": "ephemeral", "cassini.pool": "burst"})
    listing = inventory.Listing((pool,), (service.domain.ephemeral_machine(worker, pool),), {})
    for _ in range(3):
        service.write_ssh(listing)
    assert alias in _hosts(path.read_text())
    assert _hosts(path.read_text())[alias]["HostName"] == f"{builder.name}.{TAILNET}"
    service.write_ssh(listing, deleted=frozenset({"different-incarnation"}))
    assert alias in _hosts(path.read_text())
    service.write_ssh(listing, deleted=frozenset({builder.id}))
    assert alias not in _hosts(path.read_text())
    assert "fleet-burst-1" in _hosts(path.read_text())


def test_builder_sections_keep_other_builders_and_replace_recycled_names(tmp_path):
    from dataclasses import replace

    from cassini.fleet import sshconfig

    path = tmp_path / "fleet.conf"
    pool = _pool()
    one = replace(_server("bake-one", id_="901"), labels={"cassini.fleet": "builder"})
    two = replace(_server("bake-two", id_="902"), labels={"cassini.fleet": "builder"})
    sshconfig.write([(pool, [one])], path=path)
    sshconfig.write([(pool, [two])], path=path)
    assert set(_hosts(path.read_text())) == {"fleet-bake-one", "fleet-bake-two"}
    replaced = replace(one, id="903")
    sshconfig.write([(pool, [replaced])], path=path)
    hosts = _hosts(path.read_text())
    assert hosts["fleet-bake-one"]["HostKeyAlias"].endswith("-903")
    assert "-901" not in hosts["fleet-bake-one"]["HostKeyAlias"]
    sshconfig.write([], path=path, deleted=frozenset({"903"}))
    assert set(_hosts(path.read_text())) == {"fleet-bake-two"}


@pytest.mark.parametrize("result", ["deleted", "kept", "failed", "planned"])
def test_reconcile_removes_a_stale_builder_route_only_after_confirmed_deletion(tmp_path, monkeypatch, result):
    from dataclasses import replace
    from types import SimpleNamespace

    from cassini.fleet import gate, inventory, reconcile, service, sshconfig, sweep

    path = tmp_path / "fleet.conf"
    monkeypatch.setenv(sshconfig.PATH_ENV, str(path))
    pool = _pool()
    builder = replace(_server("bake-stale", id_="901"), labels={"cassini.fleet": "builder", "cassini.pool": pool.name})
    worker = _server("worker-live")
    sshconfig.write([(pool, [builder, worker])])
    listing = inventory.Listing((pool,), (service.domain.ephemeral_machine(worker, pool),), {})
    found = sweep.Swept((sweep.StaleBuilder(pool.name, builder),))
    if result != "planned":
        now = datetime.now(timezone.utc)
        reply = {
            "deleted": gate.Deleted(builder, now),
            "kept": gate.Kept("renewed", "fresh"),
            "failed": gate.Failed("refused"),
        }[result]
        monkeypatch.setattr(gate, "delete_builder", lambda *a, **kw: reply)
        found = reconcile._sweep_through_the_gate(
            found, SimpleNamespace(pool_named=lambda _: pool), lambda _: object(), lambda: now
        )
    reconciled = reconcile.Reconciled(fleet=listing, applied=result != "planned", decisions=(), builders=found)
    assert reconciled.deleted == (frozenset({builder.id}) if result == "deleted" else frozenset())
    service.write_ssh(listing, deleted=reconciled.deleted)
    hosts = _hosts(path.read_text())
    assert ("fleet-bake-stale" in hosts) is (result != "deleted")
    assert "fleet-worker-live" in hosts
