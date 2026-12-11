"""One contract per port, over every adapter that serves it (cassini-2i57.16).

The ports were promises in docstrings (the review's AR-06): each adapter's
own suite pinned its behaviour alone, so two adapters could drift apart on
the same promise while every suite stayed green. This suite is the one
place a port's promise is asserted: one test, parametrized over every
adapter of `CloudMutator` -- the fake world's (fleet/fake.py), Hetzner's
against the local HTTP server (tests/test_fleet_hetzner.py's FakeHetzner,
the real hcloud SDK and transport), and AWS's against the botocore stub
(tests/test_fleet_aws.py's FakeAWS, real botocore clients). A promise here
holds of all three at once, or it is not the port's; each adapter's own
suite keeps what only it does.

The questions, and the tests that answer them:

    a name another server carries?      ProviderError, never OutOfCapacity
    a server the provider holds none?   ProviderError, never a bare exception
    no stock for any pair?              OutOfCapacity, and nothing created
    which entry name does an archive
    write for one server?               the same one, the rsync archive's or
                                        the fake's (the review's A11/DRY-16)
    how are images ordered, a server
    found in a listing?                 ports.newest / ports.find, by
                                        policy.newest_key
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from cassini.fleet import ports
from cassini.fleet.archive import RsyncArchiver
from cassini.fleet.domain import CloudServer, Kind, Machine, ServerRequest
from cassini.fleet.fake import FakeArchiver, FakeProvider
from cassini.fleet.ports import CloudImage, OutOfCapacity, ProviderError
from tests.test_fleet_aws import TYPES, UBUNTU_SSM, ZONES, FakeAWS, _clients
from tests.test_fleet_hetzner import TOKEN, FakeHetzner

FLEET_LABELS = {"cassini.fleet": "ephemeral", "cassini.pool": "burst"}
# An id no adapter's world holds a server of: a number, as Hetzner's and the
# fake's ids are, and an EC2 instance id's shape, so each adapter takes it
# as an id it must answer for.
MISSING_HETZNER = "404"
MISSING_AWS = "i-0123456789abcdef0"


class _Driver:
    """The one surface the contract needs of an adapter under test: a
    provider, a request it can create with, and a knob for each refusal."""

    provider: Any
    missing_id: str

    def request(self, name: str = "burst-1") -> ServerRequest:
        raise NotImplementedError

    def taken(self, name: str) -> None:
        raise NotImplementedError

    def no_stock(self) -> None:
        raise NotImplementedError

    def servers(self) -> int:
        raise NotImplementedError


class Fake(_Driver):
    """FakeProvider over an empty world file, the Hetzner-kind one the fleet
    itself builds for a pool of that provider."""

    missing_id = MISSING_HETZNER

    def __init__(self, world: Path) -> None:
        self.world = world
        world.write_text(json.dumps({"servers": []}))
        self.provider = FakeProvider(world)

    def request(self, name: str = "burst-1") -> ServerRequest:
        return ServerRequest(
            name=name, server_types=("ccx63",), locations=("hel1",), image="cassini-box", labels=FLEET_LABELS
        )

    def taken(self, name: str) -> None:
        world = json.loads(self.world.read_text())
        world["servers"].append(
            {
                "id": "101",
                "name": name,
                "server_type": "ccx63",
                "location": "hel1",
                "status": "running",
                "created_at": "2026-11-22T09:00:00+00:00",
                "labels": dict(FLEET_LABELS),
            }
        )
        self.world.write_text(json.dumps(world))

    def no_stock(self) -> None:
        world = json.loads(self.world.read_text())
        world["out_of_stock"] = [["ccx63", "hel1"]]
        self.world.write_text(json.dumps(world))

    def servers(self) -> int:
        return len(json.loads(self.world.read_text())["servers"])


class Hetzner(_Driver):
    """The real Hetzner adapter against a FakeHetzner HTTP server, as
    tests/test_fleet_hetzner.py drives it."""

    missing_id = MISSING_HETZNER

    def __init__(self, api: FakeHetzner, provider: Any) -> None:
        self.api = api
        self.provider = provider

    def request(self, name: str = "burst-1") -> ServerRequest:
        return ServerRequest(
            name=name, server_types=("ccx63",), locations=("hel1",), image="cassini-box", labels=FLEET_LABELS
        )

    def taken(self, name: str) -> None:
        self.api.add_server(name, FLEET_LABELS)

    def no_stock(self) -> None:
        self.api.refuse[("ccx63", "hel1")] = (412, "resource_unavailable")

    def servers(self) -> int:
        return len(self.api.servers)


class Aws(_Driver):
    """The real AWS adapter over real botocore clients whose calls FakeAWS
    answers, as tests/test_fleet_aws.py drives it."""

    missing_id = MISSING_AWS

    def __init__(self, account: FakeAWS, provider: Any) -> None:
        self.account = account
        self.provider = provider

    def request(self, name: str = "burst-1") -> ServerRequest:
        return ServerRequest(
            name=name,
            server_types=TYPES,
            locations=ZONES,
            image=UBUNTU_SSM,
            labels=FLEET_LABELS,
            user_data="#cloud-config\nhostname: burst-1\n",
        )

    def taken(self, name: str) -> None:
        self.provider.create_server(self.request(name))

    def no_stock(self) -> None:
        for market in ("spot", "on-demand"):
            for server_type in TYPES:
                for zone in ZONES:
                    self.account.refuse[(market, server_type, zone)] = "InsufficientInstanceCapacity"

    def servers(self) -> int:
        return len(self.account.instances)


@pytest.fixture
def fake_driver(tmp_path: Path) -> Fake:
    return Fake(tmp_path / "contract-world.json")


@pytest.fixture
def hetzner_driver(monkeypatch: pytest.MonkeyPatch) -> Hetzner:
    from cassini.fleet import hetzner

    api = FakeHetzner()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            url = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            status, payload = api.handle(self.command, url.path, parse_qs(url.query), body)
            data = b"" if payload is None else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_DELETE = _serve

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("HCLOUD_TOKEN", TOKEN)
    monkeypatch.setenv("HCLOUD_ENDPOINT", f"http://127.0.0.1:{server.server_address[1]}/v1")
    monkeypatch.delenv("CASSINI_FLEET_FAKE", raising=False)
    yield Hetzner(api, hetzner.from_environment())
    server.shutdown()
    server.server_close()


@pytest.fixture
def aws_driver(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Aws:
    from cassini.fleet import aws

    # No developer ~/.aws or AWS_* setting reaches the clients, as
    # test_fleet_aws.py's own autouse guard ensures there.
    for var in [v for v in os.environ if v.startswith("AWS_")]:
        monkeypatch.delenv(var)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-aws-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-aws-credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    account = FakeAWS()
    ec2, ssm = _clients(account)
    yield Aws(account, aws.AwsProvider(ec2, ssm, market="spot"))


@pytest.fixture(params=["fake", "hetzner", "aws"])
def adapter(request: pytest.FixtureRequest) -> _Driver:
    """One CloudMutator per adapter, with the knobs that arrange each
    refusal: the fleet's own fake, Hetzner's, and AWS's."""
    return request.getfixturevalue(
        {"fake": "fake_driver", "hetzner": "hetzner_driver", "aws": "aws_driver"}[request.param]
    )


# --- CloudMutator: the same refusals on every adapter --------------------------


def test_a_name_another_server_carries_is_refused_not_retried(adapter: _Driver):
    """The port's promise (the review's TQ-09): a taken name is a
    ProviderError naming the server, never OutOfCapacity, which would move
    the request on to the next pool and create a second server beside the
    first."""
    adapter.taken("burst-1")

    with pytest.raises(ProviderError) as caught:
        adapter.provider.create_server(adapter.request())

    assert not isinstance(caught.value, OutOfCapacity)
    assert "burst-1" in str(caught.value)
    assert adapter.servers() == 1


def test_a_server_the_provider_holds_none_of_is_refused(adapter: _Driver):
    """A call naming a server the provider does not hold is a ProviderError
    that names the call, never a bare exception the caller cannot tell from
    a defect (the review's PP-06, aws._instance's bare ValueError)."""
    with pytest.raises(ProviderError) as caught:
        adapter.provider.snapshot_server(adapter.missing_id, "cassini-box", FLEET_LABELS)

    assert not isinstance(caught.value, OutOfCapacity)
    assert adapter.missing_id in str(caught.value)


def test_no_stock_for_any_pair_is_out_of_capacity(adapter: _Driver):
    """Every (type, location) pair refused for stock is OutOfCapacity, the
    one refusal that moves a request on to the next pool, and no server was
    made on the way to it."""
    adapter.no_stock()

    with pytest.raises(OutOfCapacity):
        adapter.provider.create_server(adapter.request())

    assert adapter.servers() == 0


# --- Archiver: one entry name per server ---------------------------------------


def _machine(server_id: str | None) -> Machine:
    server = (
        None
        if server_id is None
        else CloudServer(
            id=server_id,
            name="burst-7",
            server_type="ccx63",
            location="hel1",
            status="running",
            created_at=datetime(2026, 11, 22, 9, 0, tzinfo=timezone.utc),
            labels=dict(FLEET_LABELS),
        )
    )
    return Machine(
        name="burst-7", kind=Kind.EPHEMERAL, ssh_alias="fleet-burst-7", max_runs=1, server=server, pool="burst"
    )


@pytest.mark.parametrize("server_id", ["107", None])
def test_every_archiver_names_one_servers_entry_alike(tmp_path: Path, server_id: str | None):
    """The port's promise (the review's A11): whatever copies the results,
    the entry it writes for one server is named the same way, `<name>-<id>`
    (or the name, for a machine whose server is gone), so retention, which
    reads the name through the port, never matches a live server's results
    by the wrong name and prunes them."""
    world = tmp_path / "world.json"
    world.write_text("{}")
    machine = _machine(server_id)
    expected = "burst-7-107" if server_id is not None else "burst-7"

    assert RsyncArchiver(tmp_path / "archive").entry_name(machine) == expected
    assert FakeArchiver(world, tmp_path / "archive").entry_name(machine) == expected


# --- ports.newest and ports.find ------------------------------------------------


def _listed_image(id_: str, created: datetime) -> CloudImage:
    return CloudImage(id=id_, description="cassini-box", created_at=created, labels={"cassini.fleet": "image"})


def test_the_newest_image_is_by_creation_then_id():
    """The one ordering rule every adapter applies to a provider's images
    (the review's DRY-24): by creation, then id, a numeric id ordering as a
    number (policy.newest_key). The images are read as listed, labels and
    all, and never written to."""
    then = datetime(2026, 11, 22, 9, 0, tzinfo=timezone.utc)
    later = then + timedelta(hours=1)
    older = _listed_image("9002", then)
    newer = _listed_image("9001", later)

    assert ports.newest((older, newer)) is newer
    assert ports.newest((newer, older)) is newer
    assert ports.newest(()) is None
    # Same creation: the id orders, "10" past "9" as numbers do.
    assert ports.newest((_listed_image("9", then), _listed_image("10", then))).id == "10"


def test_a_server_is_found_in_a_listing_by_its_id():
    """The one lookup every reader of a listing applies (DRY-24): the server
    an id names, or None when the listing holds none of it -- an absence
    that is `unknown`, never a witness that it is gone."""
    burst = CloudServer(
        id="101",
        name="burst-1",
        server_type="ccx63",
        location="hel1",
        status="running",
        created_at=datetime(2026, 11, 22, 9, 0, tzinfo=timezone.utc),
        labels=dict(FLEET_LABELS),
    )
    other = replace(burst, id="102", name="burst-2")

    assert ports.find("101", (other, burst)) is burst
    assert ports.find("404", (other, burst)) is None
