"""The Hetzner Cloud adapter, driven over HTTP (cassini-9rx5.3).

Every test except the live one builds the adapter the way the fleet does,
through `hetzner.from_environment()`, and points it at `FakeHetzner`: a
localhost HTTP server that answers the Hetzner Cloud API's own paths with its
own JSON shapes. The real `hcloud` SDK, the real `requests` transport, and the
adapter's real error handling all run; only the far end is local. No test but
the live one reaches Hetzner.

The questions the fleet asks of the adapter, and the tests that answer them:

    which temporary servers exist?          listing sends the selector, reads every page
    what does each one cost?                the hourly price for its own location
    no stock for my first choice?           create falls through, in order
    no stock anywhere?                      OutOfCapacity, after every pair
    a refusal that is not about stock?      ProviderError at once, never OutOfCapacity
    one primary IP per server?              IPv4 only unless the request asks for IPv6
    does the server join the tailnet?       the rendered cloud-init reaches Hetzner whole
    delete a server that is already gone?   success
    a snapshot Hetzner gave up writing?     failed, from its errored create action
    a server Hetzner failed to create?      failed, from its errored create_server action,
                                            unless it runs or is being deleted
"""

from __future__ import annotations

import json
import os
import socket
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from cassini.fleet import billing_service, hetzner, reconcile, transitions
from cassini.fleet import context as context_mod
from cassini.fleet.domain import (
    DEADLINE_LABEL,
    EPHEMERAL_SELECTOR,
    FLEET_LABEL,
    PHASE_LABEL,
    POOL_LABEL,
    SEEN_AT_LABEL,
    ServerRequest,
)
from cassini.fleet.outcome import DONE
from cassini.fleet.phases import Reported
from cassini.fleet.ports import Gone, OutOfCapacity, ProviderError
from tests.fleet_world import IDLE, WITNESS, WITNESS_READS, code, condemned, stamp

TOKEN = "test-token"
FLEET_LABELS = {FLEET_LABEL: "ephemeral", POOL_LABEL: "burst"}
CREATED = "2026-11-22T09:00:00+00:00"

# Hetzner prices a server type per location; the adapter must read the entry
# for the server's own location, so the two differ here.
PRICES = {
    "ccx63": {"hel1": ("0.5000", "0.5950"), "fsn1": ("0.6000", "0.7140")},
    "ccx53": {"hel1": ("0.2500", "0.2975"), "fsn1": ("0.3000", "0.3570")},
}


def _server_type(name: str) -> dict[str, Any]:
    return {
        "id": {"ccx63": 99, "ccx53": 98}[name],
        "name": name,
        "description": name.upper(),
        "cores": 48,
        "memory": 192.0,
        "disk": 960,
        "storage_type": "local",
        "cpu_type": "dedicated",
        "architecture": "x86",
        "prices": [
            {
                "location": location,
                "price_hourly": {"net": net, "gross": gross},
                "price_monthly": {"net": "300.0000", "gross": "357.0000"},
                "included_traffic": 21990232555520,
                "price_per_tb_traffic": {"net": "1.0000", "gross": "1.1900"},
            }
            for location, (net, gross) in PRICES[name].items()
        ],
        "locations": [],
    }


def _location(name: str) -> dict[str, Any]:
    return {
        "id": {"hel1": 3, "fsn1": 1, "nbg1": 2}[name],
        "name": name,
        "description": name,
        "country": "FI" if name == "hel1" else "DE",
        "city": name,
        "latitude": 0.0,
        "longitude": 0.0,
        "network_zone": "eu-central",
    }


def _matches(labels: dict[str, str], selector: str) -> bool:
    """The label-selector forms Hetzner documents that the fleet could send:
    `k=v`, `k!=v`, `k` and `!k`, joined by commas."""
    for term in filter(None, (t.strip() for t in selector.split(","))):
        if "!=" in term:
            key, value = term.split("!=", 1)
            if labels.get(key) == value:
                return False
        elif "=" in term:
            key, value = term.split("=", 1)
            if labels.get(key) != value:
                return False
        elif term.startswith("!"):
            if term[1:] in labels:
                return False
        elif term not in labels:
            return False
    return True


class FakeHetzner:
    """The slice of the Hetzner Cloud API the adapter uses, in memory."""

    def __init__(self) -> None:
        self.servers: dict[int, dict[str, Any]] = {}
        # Server id -> the actions GET /servers/{id}/actions lists for it:
        # its create_server first, as Hetzner's create answers it
        # (cassini-2i57.37), then any a test adds.
        self.server_actions: dict[int, list[dict[str, Any]]] = {}
        self.snapshots: list[dict[str, Any]] = []
        # Image id -> the actions GET /images/{id}/actions lists for it: the
        # create_image that writes it, whose status ends in success or error.
        self.image_actions: dict[int, list[dict[str, Any]]] = {}
        self.firewalls: list[dict[str, Any]] = []
        # (server_type, location) -> (HTTP status, API error code)
        self.refuse: dict[tuple[str, str], tuple[int, str]] = {}
        self.requests: list[dict[str, Any]] = []
        self._next_id = 1000
        self._lock = threading.Lock()

    # --- world setup -----------------------------------------------------

    def add_server(
        self,
        name: str,
        labels: dict[str, str],
        server_type: str = "ccx63",
        location: str = "hel1",
        ipv4: str | None = "203.0.113.10",
        created: str = CREATED,
    ) -> dict[str, Any]:
        with self._lock:
            self._next_id += 1
            server_id = self._next_id
        raw = {
            "id": server_id,
            "name": name,
            "status": "running",
            "created": created,
            "public_net": {
                "ipv4": None if ipv4 is None else {"id": server_id + 5000, "ip": ipv4, "blocked": False, "dns_ptr": ""},
                "ipv6": None,
                "floating_ips": [],
                "firewalls": [],
            },
            "private_net": [],
            "server_type": _server_type(server_type),
            "location": _location(location),
            "image": None,
            "iso": None,
            "rescue_enabled": False,
            "locked": False,
            "backup_window": None,
            "outgoing_traffic": 0,
            "ingoing_traffic": 0,
            "included_traffic": 0,
            "protection": {"delete": False, "rebuild": False},
            "labels": dict(labels),
            "volumes": [],
            "load_balancers": [],
            "primary_disk_size": 960,
            "placement_group": None,
        }
        self.servers[server_id] = raw
        # A server already there was created long ago, and its create went
        # through.
        self.server_actions[server_id] = [
            {**_action("create_server", server_id), "status": "success", "progress": 100, "finished": created}
        ]
        return raw

    def fail_create(self, server_id: int) -> None:
        """Hetzner's create of the server ends in error: its create_server
        action says so, with the error the API's Action carries."""
        [create] = [a for a in self.server_actions[server_id] if a["command"] == "create_server"]
        create.update(
            status="error",
            finished=CREATED,
            error={"code": "action_failed", "message": "the fake failed to create the server", "details": {}},
        )

    def add_action(self, server_id: int, command: str, status: str) -> dict[str, Any]:
        """Another action on the server, finished in `status`."""
        with self._lock:
            self._next_id += 1
            action_id = self._next_id + 90000
        action = {**_action(command, server_id), "id": action_id, "status": status, "finished": CREATED}
        if status == "error":
            action["error"] = {"code": "action_failed", "message": f"the fake failed {command}", "details": {}}
        self.server_actions[server_id].append(action)
        return action

    def calls(self, method: str, path: str) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["method"] == method and r["path"] == path]

    # --- the API ---------------------------------------------------------

    def handle(self, method: str, path: str, query: dict[str, list[str]], body: Any) -> tuple[int, Any]:
        parts = [p for p in path.split("/") if p]
        if parts[:1] != ["v1"]:
            return 404, _error("not_found", "no such endpoint")
        parts = parts[1:]
        if parts == ["servers"] and method == "GET":
            selector = query.get("label_selector", [""])[0]
            found = [s for s in sorted(self.servers.values(), key=lambda s: s["id"]) if _matches(s["labels"], selector)]
            return 200, _page(found, "servers", query)
        if parts == ["servers"] and method == "POST":
            return self._create(body)
        if len(parts) == 2 and parts[0] == "servers":
            server = self.servers.get(int(parts[1]))
            if server is None:
                return 404, _error("not_found", f"server with ID '{parts[1]}' not found")
            if method == "PUT":
                if "labels" in body:
                    server["labels"] = dict(body["labels"])
                return 200, {"server": server}
            if method == "DELETE":
                del self.servers[server["id"]]
                self.server_actions.pop(server["id"], None)
                return 200, {"action": _action("delete_server", server["id"])}
            if method == "GET":
                return 200, {"server": server}
        if len(parts) == 3 and parts[0] == "servers" and parts[2] == "actions" and method == "GET":
            # GET /servers/{id}/actions: "Returns all Action objects for a
            # Server", filtered by `status` (cloud.spec.json, list_server_actions).
            if int(parts[1]) not in self.servers:
                return 404, _error("not_found", f"server with ID '{parts[1]}' not found")
            statuses = query.get("status", [])
            actions = self.server_actions.get(int(parts[1]), [])
            return 200, _page([a for a in actions if not statuses or a["status"] in statuses], "actions", query)
        if len(parts) == 4 and parts[0] == "servers" and parts[2:] == ["actions", "create_image"] and method == "POST":
            server = self.servers.get(int(parts[1]))
            if server is None:
                return 404, _error("not_found", f"server with ID '{parts[1]}' not found")
            return self._create_image(server, body)
        if parts == ["images"] and method == "GET":
            types = query.get("type", [])
            selector = query.get("label_selector", [""])[0]
            found = [
                i
                for i in self.snapshots
                if (not types or i["type"] in types) and _matches(i.get("labels", {}), selector)
            ]
            return 200, _page(found, "images", query)
        if len(parts) == 3 and parts[0] == "images" and parts[2] == "actions" and method == "GET":
            if not any(str(i["id"]) == parts[1] for i in self.snapshots):
                return 404, _error("not_found", f"image with ID '{parts[1]}' not found")
            statuses = query.get("status", [])
            actions = self.image_actions.get(int(parts[1]), [])
            return 200, _page([a for a in actions if not statuses or a["status"] in statuses], "actions", query)
        if len(parts) == 2 and parts[0] == "images" and method == "DELETE":
            before = len(self.snapshots)
            self.snapshots = [i for i in self.snapshots if str(i["id"]) != parts[1]]
            if len(self.snapshots) == before:
                return 404, _error("not_found", f"image with ID '{parts[1]}' not found")
            return 204, None
        if parts == ["firewalls"] and method == "GET":
            name = query.get("name", [None])[0]
            found = [f for f in self.firewalls if name is None or f["name"] == name]
            return 200, _page(found, "firewalls", query)
        return 404, _error("not_found", f"no fake for {method} {path}")

    def _create(self, body: dict[str, Any]) -> tuple[int, Any]:
        pair = (body["server_type"], body.get("location"))
        if pair in self.refuse:
            status, code = self.refuse[pair]
            return status, _error(code, f"{code} for {pair[0]} in {pair[1]}")
        if any(s["name"] == body["name"] for s in self.servers.values()):
            return 409, _error("uniqueness_error", "server name is already used")
        raw = self.add_server(
            body["name"],
            body.get("labels", {}),
            server_type=body["server_type"],
            location=body["location"],
            ipv4="203.0.113.77",
            created=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        raw["status"] = "initializing"
        # The answer's create_server action is the one the server's own
        # actions list, still running; start_server follows it.
        create, start = _action("create_server", raw["id"]), _action("start_server", raw["id"])
        start["id"] += 1
        self.server_actions[raw["id"]] = [create, start]
        return 201, {"server": raw, "action": create, "next_actions": [start], "root_password": None}

    def _create_image(self, server: dict[str, Any], body: dict[str, Any]) -> tuple[int, Any]:
        """POST /servers/{id}/actions/create_image: the image comes back at
        once, `creating`, and becomes `available` when Hetzner has written it."""
        with self._lock:
            self._next_id += 1
            image_id = self._next_id + 50000
        image = {
            "id": image_id,
            "type": body.get("type", "snapshot"),
            "status": "creating",
            "name": None,
            "description": body.get("description", ""),
            "image_size": None,
            "disk_size": 80,
            "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "created_from": {"id": server["id"], "name": server["name"]},
            "bound_to": None,
            "os_flavor": "ubuntu",
            "os_version": "24.04",
            "rapid_deploy": False,
            "protection": {"delete": False},
            "deprecated": None,
            "labels": dict(body.get("labels") or {}),
            "architecture": "x86",
        }
        self.snapshots.append(image)
        action = _action("create_image", server["id"])
        action["resources"].append({"id": image_id, "type": "image"})
        self.image_actions[image_id] = [action]
        return 201, {"image": image, "action": action}

    def fail_image(self, image_id: int) -> None:
        """Hetzner gives up writing the image: its create_image action ends
        in error, and the image itself still says `creating`."""
        for action in self.image_actions.setdefault(image_id, [_action("create_image", image_id)]):
            action.update(
                status="error",
                finished=CREATED,
                error={"code": "fake_failure", "message": "the fake gave up writing the image", "details": {}},
            )


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": {}}}


def _action(command: str, server_id: int) -> dict[str, Any]:
    return {
        "id": server_id + 9000,
        "command": command,
        "status": "running",
        "progress": 0,
        "started": CREATED,
        "finished": None,
        "resources": [{"id": server_id, "type": "server"}],
        "error": None,
    }


def _page(items: list[dict[str, Any]], key: str, query: dict[str, list[str]]) -> dict[str, Any]:
    page = int(query.get("page", ["1"])[0])
    per_page = int(query.get("per_page", ["25"])[0])
    last = max(1, -(-len(items) // per_page))
    return {
        key: items[(page - 1) * per_page : page * per_page],
        "meta": {
            "pagination": {
                "page": page,
                "per_page": per_page,
                "previous_page": page - 1 if page > 1 else None,
                "next_page": page + 1 if page < last else None,
                "last_page": last,
                "total_entries": len(items),
            }
        },
    }


@pytest.fixture
def api(monkeypatch):
    """A running FakeHetzner, with HCLOUD_TOKEN and HCLOUD_ENDPOINT pointing
    the adapter at it."""
    fake = FakeHetzner()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            url = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            query = parse_qs(url.query)
            fake.requests.append(
                {
                    "method": self.command,
                    "path": url.path.removeprefix("/v1"),
                    "query": query,
                    "body": body,
                    "authorization": self.headers.get("Authorization"),
                }
            )
            status, payload = fake.handle(self.command, url.path, query, body)
            # 204 No Content, as Hetzner answers DELETE /images/{id}, has no body.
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
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("HCLOUD_TOKEN", TOKEN)
    monkeypatch.setenv("HCLOUD_ENDPOINT", f"http://127.0.0.1:{server.server_address[1]}/v1")
    monkeypatch.delenv("CASSINI_FLEET_FAKE", raising=False)
    yield fake
    server.shutdown()
    server.server_close()


@pytest.fixture
def provider(api):
    from cassini.fleet import hetzner

    return hetzner.from_environment()


def _request(**overrides: Any) -> ServerRequest:
    fields: dict[str, Any] = {
        "name": "burst-1",
        "server_types": ("ccx63", "ccx53"),
        "locations": ("hel1", "fsn1"),
        "image": "cassini-box",
        "labels": FLEET_LABELS,
    }
    fields.update(overrides)
    return ServerRequest(**fields)


def _attempts(api: FakeHetzner) -> list[tuple[str, str]]:
    return [(r["body"]["server_type"], r["body"]["location"]) for r in api.calls("POST", "/servers")]


# --- configuration -------------------------------------------------------


@pytest.mark.parametrize("token", [None, "", "   "])
def test_a_missing_token_is_refused_by_name(monkeypatch, token):
    """The fleet cannot list anything without a token, and the operator
    needs to know which variable to set."""
    from cassini.fleet import hetzner

    if token is None:
        monkeypatch.delenv("HCLOUD_TOKEN", raising=False)
    else:
        monkeypatch.setenv("HCLOUD_TOKEN", token)
    with pytest.raises(ProviderError, match="HCLOUD_TOKEN"):
        hetzner.from_environment()


# --- listing --------------------------------------------------------------


def test_listing_sends_the_selector_and_returns_only_matching_servers(api, provider):
    """The provider's labels are the inventory. The selector goes to Hetzner
    verbatim, and a server outside it is never returned, whoever made it."""
    api.add_server("burst-1", FLEET_LABELS, server_type="ccx63", location="hel1", ipv4="203.0.113.10")
    api.add_server("burst-2", FLEET_LABELS, server_type="ccx53", location="fsn1", ipv4=None)
    api.add_server("burst-other", {FLEET_LABEL: "ephemeral", POOL_LABEL: "other"})
    api.add_server("dolt-backup", {"role": "backup"})

    selector = f"{EPHEMERAL_SELECTOR},{POOL_LABEL}=burst"
    servers = {s.name: s for s in provider.list_servers(selector)}

    assert set(servers) == {"burst-1", "burst-2"}
    [listing] = api.calls("GET", "/servers")
    assert listing["query"]["label_selector"] == [selector]
    assert listing["authorization"] == f"Bearer {TOKEN}"

    one, two = servers["burst-1"], servers["burst-2"]
    assert one.id == str(api.servers[min(api.servers)]["id"])
    assert (one.server_type, one.location, one.status, one.ipv4) == ("ccx63", "hel1", "running", "203.0.113.10")
    assert one.created_at == datetime(2026, 11, 22, 9, 0, tzinfo=timezone.utc)
    assert dict(one.labels) == FLEET_LABELS
    # Each server's own location: ccx63 in hel1 and ccx53 in fsn1, gross.
    assert one.hourly_price_eur == pytest.approx(0.5950)
    assert two.hourly_price_eur == pytest.approx(0.3570)
    assert two.ipv4 is None


def test_listing_reads_every_page(api, provider):
    """Hetzner pages its listings. A fleet that read only the first page
    would lose track of servers it is paying for."""
    for i in range(60):
        api.add_server(f"burst-{i}", FLEET_LABELS)
    assert len(provider.list_servers(EPHEMERAL_SELECTOR)) == 60
    assert len(api.calls("GET", "/servers")) >= 2


# --- creating -------------------------------------------------------------


def test_create_falls_through_out_of_stock_pairs_in_order(api, provider):
    """Stock runs out per type and location. The pool lists both in order of
    preference, so the adapter tries type by type, location by location, and
    takes the first pair Hetzner accepts."""
    api.refuse[("ccx63", "hel1")] = (412, "resource_unavailable")
    api.refuse[("ccx63", "fsn1")] = (412, "placement_error")
    # Every image the API returns carries its status (images/domain.py:30-31).
    api.snapshots = [
        {
            "id": 501,
            "type": "snapshot",
            "status": "available",
            "description": "cassini-box",
            "created": "2026-11-01T00:00:00+00:00",
        },
        {
            "id": 502,
            "type": "snapshot",
            "status": "available",
            "description": "cassini-box",
            "created": "2026-11-20T00:00:00+00:00",
        },
        {
            "id": 503,
            "type": "snapshot",
            "status": "available",
            "description": "something-else",
            "created": "2026-11-21T00:00:00+00:00",
        },
    ]
    api.firewalls = [{"id": 71, "name": "fleet-ssh", "labels": {}, "rules": [], "applied_to": []}]

    server = provider.create_server(
        _request(ssh_keys=("maintainer",), firewalls=("fleet-ssh",), user_data="#cloud-config\n")
    )

    assert _attempts(api) == [("ccx63", "hel1"), ("ccx63", "fsn1"), ("ccx53", "hel1")]
    assert (server.name, server.server_type, server.location) == ("burst-1", "ccx53", "hel1")
    assert server.status == "initializing"
    assert dict(server.labels) == FLEET_LABELS
    assert server.hourly_price_eur == pytest.approx(0.2975)
    accepted = api.calls("POST", "/servers")[-1]["body"]
    # The newest snapshot with the pool's description, by id; firewalls by id.
    assert accepted["image"] == 502
    assert accepted["ssh_keys"] == ["maintainer"]
    assert accepted["firewalls"] == [{"firewall": 71}]
    assert accepted["user_data"] == "#cloud-config\n"
    assert accepted["labels"] == FLEET_LABELS
    assert [s.name for s in provider.list_servers(EPHEMERAL_SELECTOR)] == ["burst-1"]


def test_a_server_is_created_with_ipv4_only_unless_the_request_asks_for_ipv6(api, provider):
    """cassini-9rx5.11: the account allows 10 primary IPs and beads-dolt holds
    2, so a fleet server takes one, IPv4. IPv6-only is out because the
    salesagent build pulls from ghcr.io and github.com, which have no AAAA
    records. Without an explicit public_net Hetzner gives every server both."""
    provider.create_server(_request())
    provider.create_server(_request(name="burst-2", ipv6=True))
    first, second = (call["body"] for call in api.calls("POST", "/servers"))
    assert first["public_net"] == {"enable_ipv4": True, "enable_ipv6": False}
    assert second["public_net"] == {"enable_ipv4": True, "enable_ipv6": True}


def test_a_builder_is_created_as_a_server_is(api, provider):
    """cassini-9rx5.39: a Hetzner server that powers itself off is kept,
    off, until it is deleted, so the bake's builder needs nothing a server
    does not have; the same request, user data uncompressed."""
    user_data = "#cloud-config\nhostname: bake-burst-1\n"
    provider.create_server(_request(name="burst-1", user_data=user_data))
    builder = provider.create_builder(_request(name="bake-burst-1", user_data=user_data))
    server_body, builder_body = (call["body"] for call in api.calls("POST", "/servers"))
    assert {k: v for k, v in builder_body.items() if k != "name"} == {
        k: v for k, v in server_body.items() if k != "name"
    }
    assert builder_body["user_data"] == user_data
    assert builder.name == "bake-burst-1"


def test_the_rendered_cloud_init_reaches_hetzner_whole(api, provider, tmp_path):
    """The user_data the service renders goes to Hetzner byte for byte: the
    server's own name as its tailnet hostname, and the auth key it joins with.
    A placeholder key; the real one never enters a test."""
    from cassini.fleet import service
    from cassini.fleet.domain import Pool

    key = "tskey-auth-PLACEHOLDER0-NOTAREALKEY0000"
    key_file = tmp_path / "authkey"
    key_file.write_text(key + "\n")
    # The token the server's idle guard deletes it with (cassini-9rx5.23).
    token_file = tmp_path / "hcloud-token"
    token_file.write_text(TOKEN + "\n")
    # The server authorizes the .pub beside the pool's identity_file.
    (tmp_path / "fleet-key.pub").write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPLACEHOLDER0000 cassini-fleet\n")
    pool = Pool(
        identity_file=str(tmp_path / "fleet-key"),
        name="burst",
        max_servers=1,
        runs_per_server=2,
        server_types=("ccx63",),
        locations=("hel1",),
        image="cassini-box",
        tailscale_authkey_file=str(key_file),
        token_file=str(token_file),
    )
    user_data = service.user_data(pool, "burst-1")

    provider.create_server(_request(user_data=user_data))

    sent = api.calls("POST", "/servers")[0]["body"]["user_data"]
    assert sent == user_data
    assert "hostname: burst-1" in sent.splitlines() and sent.count(key) == 1


def test_create_raises_out_of_capacity_when_every_pair_is_refused(api, provider):
    """OutOfCapacity means exactly this: every pair was tried and refused for
    stock. The message names each pair, so the owner can widen the pool."""
    for pair in [("ccx63", "hel1"), ("ccx63", "fsn1"), ("ccx53", "hel1"), ("ccx53", "fsn1")]:
        api.refuse[pair] = (412, "resource_unavailable")

    with pytest.raises(OutOfCapacity) as caught:
        provider.create_server(_request())

    assert _attempts(api) == [("ccx63", "hel1"), ("ccx63", "fsn1"), ("ccx53", "hel1"), ("ccx53", "fsn1")]
    for server_type, location in _attempts(api):
        assert f"{server_type}/{location}" in str(caught.value)
    assert api.servers == {}


@pytest.mark.parametrize("empty", ["server_types", "locations"])
def test_a_request_with_no_pair_to_try_is_not_out_of_capacity(api, provider, empty):
    """OutOfCapacity says every pair was refused for stock. With none to
    try, nothing was refused, and Hetzner is never asked."""
    with pytest.raises(ProviderError) as caught:
        provider.create_server(_request(**{empty: ()}))
    assert not isinstance(caught.value, OutOfCapacity)
    assert api.requests == []


@pytest.mark.parametrize(
    "status, code",
    [(422, "invalid_input"), (403, "resource_limit_exceeded"), (401, "unauthorized")],
)
def test_a_refusal_that_is_not_about_stock_stops_at_once(api, provider, status, code):
    """A bad image, a project quota, or a revoked token fails every pair the
    same way. Reporting it as OutOfCapacity would send the owner looking for
    stock instead of fixing the configuration."""
    api.refuse[("ccx63", "hel1")] = (status, code)

    with pytest.raises(ProviderError) as caught:
        provider.create_server(_request())

    assert not isinstance(caught.value, OutOfCapacity)
    assert _attempts(api) == [("ccx63", "hel1")]
    message = str(caught.value)
    assert code in message and "ccx63/hel1" in message and "burst-1" in message


def test_a_name_already_taken_is_reported_not_retried(api, provider):
    """Two creates with one name, or a create the SDK retried after a lost
    response, meet the server that already exists. Say so by name; the next
    listing shows it."""
    api.add_server("burst-1", FLEET_LABELS)

    with pytest.raises(ProviderError) as caught:
        provider.create_server(_request())

    assert not isinstance(caught.value, OutOfCapacity)
    assert "burst-1" in str(caught.value) and "uniqueness_error" in str(caught.value)
    assert len(_attempts(api)) == 1


@pytest.mark.parametrize(
    "image, sent",
    [("123456", 123456), ("ubuntu-24.04", "ubuntu-24.04")],
)
def test_an_image_is_an_id_or_a_name_when_no_snapshot_matches(api, provider, image, sent):
    """A snapshot has a description, not a name, so the pool's `image` is
    looked up among snapshots first. A number is an id; anything else no
    snapshot matches goes to Hetzner as a system image name."""
    api.snapshots = [{"id": 9, "type": "snapshot", "description": "unrelated", "created": CREATED}]
    provider.create_server(_request(image=image))
    assert api.calls("POST", "/servers")[0]["body"]["image"] == sent


def test_an_unknown_firewall_is_refused_before_anything_is_created(api, provider):
    """A server created without the firewall the pool asked for would be open
    to whatever that firewall was there to block."""
    with pytest.raises(ProviderError, match="no-such-firewall"):
        provider.create_server(_request(firewalls=("no-such-firewall",)))
    assert _attempts(api) == []


# --- labels and deletion ----------------------------------------------------


def test_set_labels_replaces_the_labels_and_returns_the_server(api, provider):
    """`cassini.busy-at` is the idle clock. Writing it must replace the label
    map Hetzner holds, and the next listing must read it back."""
    raw = api.add_server("burst-1", FLEET_LABELS)
    labels = {**FLEET_LABELS, "cassini.busy-at": "1795000000"}

    updated = provider.set_labels(str(raw["id"]), labels)

    assert dict(updated.labels) == labels
    [listed] = provider.list_servers(EPHEMERAL_SELECTOR)
    assert dict(listed.labels) == labels
    assert api.calls("PUT", f"/servers/{raw['id']}")[0]["body"] == {"labels": labels}


def test_set_labels_on_a_missing_server_is_a_provider_error(api, provider):
    with pytest.raises(ProviderError, match="4242"):
        provider.set_labels("4242", FLEET_LABELS)


def test_deleting_a_missing_server_succeeds(api, provider):
    """Deletion is the end state the caller wants. A server already gone,
    deleted by its own backup timer or by an operator, is that end state."""
    raw = api.add_server("burst-1", FLEET_LABELS)
    server_id = str(raw["id"])

    provider.delete_server(condemned(server_id))
    assert provider.list_servers(EPHEMERAL_SELECTOR) == []
    provider.delete_server(condemned(server_id))

    assert len(api.calls("DELETE", f"/servers/{server_id}")) == 2


@pytest.mark.parametrize("finished_status", ["success", "error"])
def test_reconcile_uses_the_builder_delete_action_finish_for_started_hours(
    api, provider, world, monkeypatch, finished_status
):
    world.make()
    start = datetime(2026, 12, 6, 4, 52, tzinfo=timezone.utc)
    ended = start + timedelta(minutes=75)
    observed = start + timedelta(minutes=130)
    raw = api.add_server(
        "bake-burst-1",
        {FLEET_LABEL: "builder", POOL_LABEL: "burst", DEADLINE_LABEL: str(int(ended.timestamp()))},
        created=start.isoformat(),
    )
    sid = raw["id"]
    action = _action("delete_server", sid)
    handle = api.handle
    delays = []

    def reply(method, path, query, body):
        if method == "DELETE" and path == f"/v1/servers/{sid}":
            if finished_status == "success":
                del api.servers[sid]
            return 200, {"action": action}
        if path == f"/v1/servers/actions/{action['id']}":
            if sum(delays) < 9:
                return 200, {"action": action}
            return 200, {"action": {**action, "status": finished_status, "finished": ended.isoformat()}}
        if path == "/v1/pricing":
            return 200, {
                "pricing": {
                    "currency": "EUR",
                    "server_types": [
                        {
                            "name": "ccx63",
                            "prices": [
                                {"location": "hel1", "price_hourly": {"net": "0.50"}, "price_monthly": {"net": "100"}}
                            ],
                        }
                    ],
                }
            }
        return handle(method, path, query, body)

    monkeypatch.setattr(api, "handle", reply)
    monkeypatch.setattr(hetzner, "time", SimpleNamespace(sleep=delays.append))
    ctx = context_mod.build()
    [pool] = ctx.config.pools
    builder = provider.read_server(str(sid))
    assert not isinstance(builder, Gone)
    billing_service.remember_builder(ctx, pool, builder)

    done = reconcile.reconcile(apply=True, context=ctx, providers=lambda _: provider, now=observed)
    labeled = transitions.billing_history(world.journal())
    [resource] = labeled.resources
    [swept] = done.builders.builders
    assert swept.outcome is not None
    assert resource.started_at == start
    assert len(api.calls("GET", f"/servers/actions/{action['id']}")) == 4
    if finished_status == "success":
        assert swept.outcome == DONE
        assert (resource.end_basis, resource.ended_at) == ("provider-delete-action", ended)
        [charge] = labeled.charges
        assert charge.amount == Decimal("1.00")
        assert charge.ended_at == ended
        before = len(api.calls("GET", "/pricing"))
        reconcile.reconcile(apply=True, context=ctx, providers=lambda _: provider, now=observed)
        assert len(api.calls("GET", "/pricing")) == before
    else:
        assert swept.outcome.failed
        assert resource.ended_at is None
        assert not labeled.charges
    assert not labeled.issues


def test_a_server_id_that_is_not_hetzners_is_a_provider_error(api, provider):
    with pytest.raises(ProviderError, match="not-a-number"):
        provider.delete_server(condemned("not-a-number"))
    assert api.requests == []


# --- each status mapped, and one server by id (cassini-2i57.23) -------------------


@pytest.mark.parametrize(
    ("status", "reported"),
    [
        ("initializing", Reported.BOOTING),
        ("starting", Reported.BOOTING),
        ("running", Reported.ACTIVE),
        ("off", Reported.OFF),
        ("deleting", Reported.DELETING),
        ("stopping", Reported.UNKNOWN),
        ("migrating", Reported.UNKNOWN),
        ("rebuilding", Reported.UNKNOWN),
        ("unknown", Reported.UNKNOWN),
        ("a-status-this-version-does-not-know", Reported.UNKNOWN),
    ],
)
def test_every_status_the_sdk_lists_maps_to_its_row_and_any_other_to_unknown(api, provider, status, reported):
    """The page's provider mapping, Hetzner column (hcloud 2.27.0
    servers/domain.py:84-100): one table in the adapter, and a status with no
    row is unknown (invariant 11). `status` keeps Hetzner's own word. A
    Hetzner server reports no reclaim: a Hetzner pool has no market."""
    raw = api.add_server("burst-1", FLEET_LABELS)
    raw["status"] = status

    [server] = provider.list_servers(EPHEMERAL_SELECTOR)

    assert (server.status, server.reported, server.reclaimed) == (status, reported, False)


def test_reading_a_server_by_id_returns_its_record(api, provider):
    raw = api.add_server("burst-1", FLEET_LABELS)
    raw["status"] = "off"

    record = provider.read_server(str(raw["id"]))

    assert not isinstance(record, Gone)
    assert (record.id, record.name, record.reported, record.self_off) == (str(raw["id"]), "burst-1", Reported.OFF, True)
    assert len(api.calls("GET", f"/servers/{raw['id']}")) == 1


def test_a_server_hetzner_answers_404_for_by_id_is_gone(api, provider):
    """`GET /servers/{id}` answering 404 `not_found` is the page's witness of
    gone on Hetzner, whose reads do not lag its writes: the server was
    deleted, from the console or by anyone, and the look can say so."""
    raw = api.add_server("burst-1", FLEET_LABELS)
    server_id = str(raw["id"])
    del api.servers[raw["id"]]

    record = provider.read_server(server_id)

    assert isinstance(record, Gone) and record.server_id == server_id
    assert "not_found" in record.witness


def test_a_by_id_read_that_fails_is_no_witness(api, provider):
    """A refused token or a server error is not an answer about the server:
    it raises, and the look keeps the server unknown."""
    with pytest.raises(ProviderError, match="not-a-number"):
        provider.read_server("not-a-number")
    raw = api.add_server("burst-1", FLEET_LABELS)
    api.handle = lambda method, path, query, body: (401, _error("unauthorized", "unable to authenticate"))  # type: ignore[method-assign]
    with pytest.raises(ProviderError, match="unauthorized"):
        provider.read_server(str(raw["id"]))


def test_delete_takes_only_what_the_gate_condemned_never_a_plain_id(api, provider):
    """cassini-2i57.9: only fleet/gate.py makes a Condemned, after it read
    the server again; an id alone is refused before any request."""
    raw = api.add_server("burst-1", FLEET_LABELS)

    with pytest.raises(TypeError):
        provider.delete_server(str(raw["id"]))

    assert api.calls("DELETE", f"/servers/{raw['id']}") == []


# --- images (cassini-9rx5.6) --------------------------------------------------

IMAGE_LABELS = {FLEET_LABEL: "image", POOL_LABEL: "burst", "cassini.created-at": "1795000000"}


def test_a_snapshot_is_requested_with_its_description_and_labels(api, provider):
    """The image comes back at once and is not ready: Hetzner is still
    writing it, and a server cannot boot from it yet."""
    raw = api.add_server("bake-burst-1", {FLEET_LABEL: "builder", POOL_LABEL: "burst"})

    image = provider.snapshot_server(str(raw["id"]), "cassini-box", IMAGE_LABELS)

    [call] = api.calls("POST", f"/servers/{raw['id']}/actions/create_image")
    assert call["body"] == {"description": "cassini-box", "type": "snapshot", "labels": IMAGE_LABELS}
    assert image.id == str(api.snapshots[0]["id"])
    assert (image.description, dict(image.labels), image.ready) == ("cassini-box", IMAGE_LABELS, False)
    assert image.created_at.tzinfo is not None


def test_snapshotting_a_missing_server_is_a_provider_error(api, provider):
    with pytest.raises(ProviderError, match="4242"):
        provider.snapshot_server("4242", "cassini-box", IMAGE_LABELS)


def test_listing_images_sends_the_selector_and_reports_which_are_ready(api, provider):
    api.snapshots = [
        {
            "id": 601,
            "type": "snapshot",
            "status": "available",
            "description": "cassini-box",
            "created": CREATED,
            "labels": IMAGE_LABELS,
        },
        {
            "id": 602,
            "type": "snapshot",
            "status": "creating",
            "description": "cassini-box",
            "created": CREATED,
            "labels": IMAGE_LABELS,
        },
        {
            "id": 603,
            "type": "snapshot",
            "status": "available",
            "description": "cassini-box",
            "created": CREATED,
            "labels": {"role": "backup"},
        },
    ]
    selector = f"{FLEET_LABEL}=image,{POOL_LABEL}=burst"

    images = {i.id: i for i in provider.list_images(selector)}

    assert {k: v.ready for k, v in images.items()} == {"601": True, "602": False}
    [listing] = api.calls("GET", "/images")
    assert listing["query"]["label_selector"] == [selector]
    assert listing["query"]["type"] == ["snapshot"]


SNAPSHOT_LABELS = {FLEET_LABEL: "snapshot", POOL_LABEL: "burst"}


def test_a_snapshot_whose_create_action_failed_is_listed_as_failed(api, provider):
    """cassini-9rx5.20: Hetzner's image says only `available` or `creating`,
    so a snapshot it gave up writing is told apart by its create_image
    action ending in error. Only an image not yet available is asked about,
    one call each, for its errored actions alone."""
    builder = api.add_server("burst-1", FLEET_LABELS)
    failed = provider.snapshot_server(str(builder["id"]), "of burst-1", SNAPSHOT_LABELS)
    writing = provider.snapshot_server(str(builder["id"]), "of burst-1 again", SNAPSHOT_LABELS)
    done = provider.snapshot_server(str(builder["id"]), "of burst-1 once more", SNAPSHOT_LABELS)
    assert (failed.ready, failed.failed) == (False, False)
    api.fail_image(int(failed.id))
    api.snapshots[-1]["status"] = "available"

    images = {i.id: i for i in provider.list_images(f"{FLEET_LABEL}=snapshot")}

    assert {k: (v.ready, v.failed) for k, v in images.items()} == {
        failed.id: (False, True),
        writing.id: (False, False),
        done.id: (True, False),
    }
    asked = [r for r in api.requests if r["method"] == "GET" and r["path"].endswith("/actions")]
    assert sorted(r["path"] for r in asked) == sorted(f"/images/{i}/actions" for i in (failed.id, writing.id))
    assert all(r["query"]["status"] == ["error"] for r in asked)


@pytest.mark.parametrize(
    ("status", "errored", "writing"),
    [
        ("creating", False, True),
        # Hetzner gave up writing it: failed, no longer being written.
        ("creating", True, False),
        ("available", False, False),
        ("unavailable", False, False),
        # A status this version does not know.
        ("frozen", False, False),
    ],
)
def test_only_a_creating_snapshot_hetzner_still_writes_is_being_written(api, provider, status, errored, writing):
    """cassini-2i57.27 review: the fleet ages out only an image the provider
    says it is still writing. An `unavailable` snapshot, or one in a status
    this version cannot read, is neither ready, being written, nor failed,
    so no deadline ever deletes it."""
    builder = api.add_server("burst-1", FLEET_LABELS)
    image = provider.snapshot_server(str(builder["id"]), "of burst-1", SNAPSHOT_LABELS)
    assert image.writing is True
    api.snapshots[-1]["status"] = status
    if errored:
        api.fail_image(int(image.id))

    [listed] = provider.list_images(f"{FLEET_LABEL}=snapshot")

    assert listed.writing is writing
    assert not (listed.writing and (listed.ready or listed.failed))


def test_an_image_whose_actions_cannot_be_read_fails_the_listing(api, provider):
    """Reading a failed snapshot as still being written is the bug this
    call exists to prevent, so an unanswered call is an error, not a guess."""
    builder = api.add_server("burst-1", FLEET_LABELS)
    provider.snapshot_server(str(builder["id"]), "of burst-1", SNAPSHOT_LABELS)
    original = api.handle

    def refuse_actions(method, path, query, body):
        if path.endswith("/actions") and method == "GET":
            return 403, _error("forbidden", "insufficient permissions")
        return original(method, path, query, body)

    api.handle = refuse_actions
    with pytest.raises(ProviderError, match="list images"):
        provider.list_images(f"{FLEET_LABEL}=snapshot")


def test_deleting_an_image_twice_succeeds(api, provider):
    api.snapshots = [{"id": 601, "type": "snapshot", "status": "available", "description": "x", "created": CREATED}]
    provider.delete_image("601")
    provider.delete_image("601")
    assert api.snapshots == []
    assert len(api.calls("DELETE", "/images/601")) == 2


def test_an_image_id_that_is_not_hetzners_is_a_provider_error(api, provider):
    with pytest.raises(ProviderError, match="not-a-number"):
        provider.delete_image("not-a-number")
    assert api.requests == []


def test_a_new_server_skips_a_newer_snapshot_still_being_written(api, provider):
    """A bake's snapshot is `creating` for minutes. A server created in that
    window boots from the newest one Hetzner can already boot from."""
    api.snapshots = [
        {
            "id": 701,
            "type": "snapshot",
            "status": "available",
            "description": "cassini-box",
            "created": "2026-11-20T00:00:00+00:00",
        },
        {
            "id": 702,
            "type": "snapshot",
            "status": "creating",
            "description": "cassini-box",
            "created": "2026-11-22T00:00:00+00:00",
        },
    ]
    provider.create_server(_request())
    assert api.calls("POST", "/servers")[0]["body"]["image"] == 701


def test_a_baked_snapshot_is_what_the_next_server_boots_from(api, provider):
    """The pool's image names the snapshot by description; once Hetzner has
    written it, the newest such snapshot is the one a new server gets."""
    builder = api.add_server("bake-burst-1", {FLEET_LABEL: "builder", POOL_LABEL: "burst"})
    image = provider.snapshot_server(str(builder["id"]), "cassini-box", IMAGE_LABELS)
    api.snapshots[-1]["status"] = "available"

    provider.create_server(_request())

    assert api.calls("POST", "/servers")[0]["body"]["image"] == int(image.id)


# --- failures of the API itself ---------------------------------------------


def test_an_unreachable_api_is_a_provider_error(monkeypatch):
    """Nothing listens on the endpoint. The fleet reports the provider as
    unlisted; it never reads that as an empty pool."""
    from cassini.fleet import hetzner

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setenv("HCLOUD_TOKEN", TOKEN)
    monkeypatch.setenv("HCLOUD_ENDPOINT", f"http://127.0.0.1:{port}/v1")
    with pytest.raises(ProviderError, match="list servers"):
        hetzner.from_environment().list_servers(EPHEMERAL_SELECTOR)


def test_a_rejected_token_is_a_provider_error(api, monkeypatch):
    from cassini.fleet import hetzner

    original = api.handle

    def reject(method, path, query, body):
        return 401, _error("unauthorized", "unable to authenticate")

    api.handle = reject  # type: ignore[method-assign]
    with pytest.raises(ProviderError, match="unauthorized"):
        hetzner.from_environment().list_servers(EPHEMERAL_SELECTOR)
    api.handle = original  # type: ignore[method-assign]


# --- the fleet service, through the adapter ---------------------------------

POOL_CONFIG = """
[pool]
name = "burst"
max_servers = 2
runs_per_server = 2
server_types = ["ccx63"]
locations = ["hel1"]
image = "cassini-box"
archive_root = "/srv/fleet-archive"
"""


def _fake_probe(tmp_path):
    """Every machine reads unreachable: this test is about the listing."""
    from cassini.fleet.fake import FakeProbe

    world = tmp_path / "probe-world.json"
    world.write_text(json.dumps({"machines": {}}))
    return FakeProbe(world)


def test_fleet_status_lists_temporary_servers_through_the_hetzner_adapter(api, tmp_path, monkeypatch):
    """With no fake world named, the service's default provider is this
    adapter, built from the environment. The pool's servers come from
    Hetzner, priced, and a server outside the pool does not appear."""
    from cassini.fleet import service

    cfg = tmp_path / "fleet.toml"
    cfg.write_text(POOL_CONFIG)
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))
    api.add_server("burst-1", FLEET_LABELS, created=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
    api.add_server("dolt-backup", {"role": "backup"})

    status = service.status(probe=_fake_probe(tmp_path))

    assert status.pool_errors == {}
    [view] = status.machines
    assert view.machine.name == "burst-1"
    assert view.machine.ssh_alias == "fleet-burst-1"
    assert view.machine.server is not None and view.machine.server.hourly_price_eur == pytest.approx(0.5950)
    assert view.state.value == "provisioning"
    [listing] = api.calls("GET", "/servers")
    assert listing["query"]["label_selector"] == [f"{EPHEMERAL_SELECTOR},{POOL_LABEL}=burst"]


def test_fleet_status_without_a_token_names_the_variable(tmp_path, monkeypatch):
    """No token: the permanent machines are still reported, and the pool says
    which variable is missing instead of reading as empty."""
    from cassini.fleet import service

    cfg = tmp_path / "fleet.toml"
    cfg.write_text('[[machine]]\nname = "worker-a-vm"\nmax_runs = 3\n' + POOL_CONFIG)
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))
    monkeypatch.delenv("CASSINI_FLEET_FAKE", raising=False)
    monkeypatch.delenv("HCLOUD_TOKEN", raising=False)

    status = service.status(probe=_fake_probe(tmp_path))

    assert [view.machine.name for view in status.machines] == ["worker-a-vm"]
    assert "HCLOUD_TOKEN" in status.pool_errors["burst"]


def test_a_pools_token_file_is_the_token_it_lists_with(api, tmp_path, monkeypatch):
    """cassini-9rx5.18: the pool names the file holding its token, never the
    token. The adapter is called with what the file holds, and HCLOUD_TOKEN,
    unset or another project's, plays no part."""
    from cassini.fleet import service

    token_file = tmp_path / "hcloud-token"
    token_file.write_text("pool-file-token\n")
    cfg = tmp_path / "fleet.toml"
    cfg.write_text(POOL_CONFIG.replace("[pool]", f'[[pool]]\ntoken_file = "{token_file}"'))
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))
    monkeypatch.setenv("HCLOUD_TOKEN", "some-other-projects-token")
    api.add_server("burst-1", FLEET_LABELS)

    status = service.status(probe=_fake_probe(tmp_path))

    assert status.pool_errors == {}
    assert [view.machine.name for view in status.machines] == ["burst-1"]
    [listing] = api.calls("GET", "/servers")
    assert listing["authorization"] == "Bearer pool-file-token"


@pytest.mark.parametrize("content", [None, "", "  \n"], ids=["missing", "empty", "blank"])
def test_a_token_file_that_holds_no_token_is_the_pools_error_naming_the_file(api, tmp_path, monkeypatch, content):
    from cassini.fleet import service

    token_file = tmp_path / "hcloud-token"
    if content is not None:
        token_file.write_text(content)
    cfg = tmp_path / "fleet.toml"
    cfg.write_text('[[machine]]\nname = "worker-a-vm"\nmax_runs = 3\n' + POOL_CONFIG + f'token_file = "{token_file}"\n')
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))

    status = service.status(probe=_fake_probe(tmp_path))

    assert [view.machine.name for view in status.machines] == ["worker-a-vm"]
    assert str(token_file) in status.pool_errors["burst"]
    assert api.calls("GET", "/servers") == []


# --- an image the fleet ages out, through the CLI (cassini-2i57.27 review) -----------
#
# Reconcile and the bake delete an image still being written once no bake can
# wait on it: 610 minutes after its creation, twice the 300-minute ceiling of
# --timeout-minutes plus ten. Only Hetzner's `creating` is being written. An
# `unavailable` snapshot, or one in a status this version cannot read, is
# kept and reported, however old: before this, both read as being written
# and were deleted.

PAST_ANY_BAKE = timedelta(hours=11)


def _pool_image(image_id: int, status: str, created: datetime) -> dict[str, Any]:
    return {
        "id": image_id,
        "type": "snapshot",
        "status": status,
        "description": "cassini-box",
        "created": created.isoformat(timespec="seconds"),
        "labels": {FLEET_LABEL: "image", POOL_LABEL: "burst"},
    }


def _fleet_cli(tmp_path, monkeypatch, *args: str, machines: str = ""):
    """`cassini fleet <args>` with one Hetzner pool served by FakeHetzner
    through the real adapter, after the `[[machine]]` tables `machines`
    declares: the pool's token file, and the key files a bake renders its
    builder's cloud-init from, are placeholders."""
    from typer.testing import CliRunner

    from cassini import main
    from tests import fleet_keys

    keys = fleet_keys.write_placeholders(tmp_path)
    cfg = tmp_path / "fleet.toml"
    pool = POOL_CONFIG.replace("/srv/fleet-archive", str(tmp_path / "archive"))
    cfg.write_text(fleet_keys.with_cloud_init_keys(machines + pool, keys))
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))
    monkeypatch.setenv("CASSINI_FLEET_SSH_CONFIG", str(tmp_path / "ssh" / "cassini-fleet.conf"))
    return CliRunner().invoke(main.app, ["fleet", *args])


@pytest.mark.parametrize("status", ["unavailable", "frozen"])
def test_reconcile_deletes_only_a_snapshot_hetzner_still_creates_past_any_bake(api, tmp_path, monkeypatch, status):
    now = datetime.now(timezone.utc)
    api.snapshots = [
        _pool_image(701, "creating", now - PAST_ANY_BAKE),
        _pool_image(702, status, now - 30 * PAST_ANY_BAKE),
    ]

    result = _fleet_cli(tmp_path, monkeypatch, "reconcile", "--apply", "--json")

    assert result.exit_code == 1, result.output
    images = {i["id"]: i for i in json.loads(result.stdout)["images"]}
    assert (images["701"]["state"], images["701"]["stuck"], code(images["701"])) == ("creating", True, "done")
    kept = images["702"]
    assert (kept["state"], kept["stuck"], kept["verdict"]["action"], code(kept)) == ("unknown", False, "keep", None)
    assert [r["path"] for r in api.requests if r["method"] == "DELETE"] == ["/images/701"]
    text = _fleet_cli(tmp_path, monkeypatch, "reconcile")
    assert "image 702" in text.stdout.replace("\n", " ") and "kept" in text.stdout


@pytest.mark.parametrize("status", ["unavailable", "frozen"])
def test_the_bakes_prune_names_a_snapshot_still_creating_past_any_bake_and_never_another(
    api, tmp_path, monkeypatch, status
):
    """A dry run: FakeHetzner has no guest to power a builder off, and the
    applied prune asks the same rule of a fresh listing."""
    from tests import fleet_salesagent

    fleet_salesagent.serve(tmp_path / "remote", monkeypatch)
    now = datetime.now(timezone.utc)
    api.snapshots = [
        _pool_image(701, "creating", now - PAST_ANY_BAKE),
        _pool_image(702, status, now - 30 * PAST_ANY_BAKE),
    ]

    result = _fleet_cli(tmp_path, monkeypatch, "bake", "--pool", "burst", "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["would_prune"] == ["701"]
    assert [r for r in api.requests if r["method"] in ("POST", "DELETE")] == []


# --- the create Action, read through the server's own actions (cassini-2i57.37) ------
#
# Hetzner answers a create with "preliminary information about the Server as
# well as an Action that covers progress of creation" (cloud.spec.json,
# info.version 1.0.0, POST /servers), whose command is `create_server` (the
# same operation's 201 example). Nothing awaited it, so a create Hetzner
# failed read as its status alone: booting, or off, and never failed. Each
# look now reads it back through GET /servers/{id}/actions, which "Returns
# all Action objects for a Server" and filters them by `status`, and a
# create_server Action in `error` (hcloud 2.27.0 actions/domain.py:45,
# `STATUS_ERROR = "error"`) is the provider mapping's `failed` row. A server
# its provider lists running keeps the phase its reading gives, active or
# unread: the page's Azure row reads the same of `Failed` with the power
# state Running. Deleting and gone outrank failed (the page's rules 1 and 3).

_RUNNING_OR_DELETING = (Reported.ACTIVE, Reported.DELETING)


@pytest.mark.parametrize(
    ("status", "reported"),
    [
        ("initializing", Reported.FAILED),
        ("starting", Reported.FAILED),
        ("off", Reported.FAILED),
        ("stopping", Reported.UNKNOWN),
        ("migrating", Reported.UNKNOWN),
        ("rebuilding", Reported.UNKNOWN),
        ("unknown", Reported.FAILED),
        ("a-status-this-version-does-not-know", Reported.FAILED),
        ("running", Reported.ACTIVE),
        ("deleting", Reported.DELETING),
    ],
)
def test_a_create_action_in_error_reads_failed_unless_the_server_runs_or_is_being_deleted(
    api, provider, status, reported
):
    """`status` keeps Hetzner's own word. A failed server is never one that
    powered itself off, so a bake never images it. The actions are asked for
    the errored alone, and only of a server whose row a failed create
    changes: a running or deleting one costs no call."""
    raw = api.add_server("burst-1", FLEET_LABELS)
    raw["status"] = status
    api.fail_create(raw["id"])

    [server] = provider.list_servers(EPHEMERAL_SELECTOR)

    assert (server.status, server.reported, server.self_off) == (status, reported, False)
    asked = api.calls("GET", f"/servers/{raw['id']}/actions")
    assert len(asked) == (0 if reported in (*_RUNNING_OR_DELETING, Reported.UNKNOWN) else 1), asked
    assert all(r["query"]["status"] == ["error"] for r in asked)


def test_only_the_create_action_in_error_makes_a_server_failed(api, provider):
    """An errored shutdown says nothing about the create: an off server
    whose create went through powered itself off, whatever else failed on
    it since."""
    raw = api.add_server("burst-1", FLEET_LABELS)
    raw["status"] = "off"
    api.add_action(raw["id"], "shutdown_server", "error")

    [server] = provider.list_servers(EPHEMERAL_SELECTOR)

    assert (server.reported, server.self_off) == (Reported.OFF, True)


def test_a_create_action_past_the_first_page_of_errors_still_reads_failed(api, provider):
    """The server's errored actions are read to the last page: Hetzner
    pages them at 50 at most (cloud.spec.json, list_server_actions'
    `per_page`, maximum 50)."""
    raw = api.add_server("burst-1", FLEET_LABELS)
    raw["status"] = "off"
    create = api.server_actions[raw["id"]].pop(0)
    for _ in range(60):
        api.add_action(raw["id"], "shutdown_server", "error")
    api.server_actions[raw["id"]].append(create)
    api.fail_create(raw["id"])

    [server] = provider.list_servers(EPHEMERAL_SELECTOR)

    assert server.reported is Reported.FAILED
    assert len(api.calls("GET", f"/servers/{raw['id']}/actions")) == 2


def test_a_create_action_still_running_or_done_leaves_the_status_row(api, provider):
    """A server just created lists its create_server running, and one long
    there its create done: each reads its status alone."""
    created = provider.create_server(_request())
    older = api.add_server("burst-2", FLEET_LABELS)
    older["status"] = "off"

    servers = {s.name: s for s in provider.list_servers(EPHEMERAL_SELECTOR)}

    assert created.reported is Reported.BOOTING
    assert (servers["burst-1"].reported, servers["burst-2"].reported) == (Reported.BOOTING, Reported.OFF)


@pytest.mark.parametrize("code,reason", [(429, "rate_limit_exceeded"), (503, "unavailable"), (404, "not_found")])
def test_one_unreadable_action_history_preserves_its_pool_listing(api, provider, code, reason):
    bad = api.add_server("burst-1", FLEET_LABELS)
    bad["status"] = "initializing"
    good = api.add_server("burst-2", FLEET_LABELS)
    good["status"] = "running"
    handle = api.handle

    def refuse_actions(method, path, query, body):
        if path.endswith(f"/servers/{bad['id']}/actions"):
            return code, _error(reason, "this server's actions are unavailable")
        return handle(method, path, query, body)

    api.handle = refuse_actions
    records = {r.name: r for r in provider.list_servers(EPHEMERAL_SELECTOR)}
    assert set(records) == {"burst-1", "burst-2"}
    unread = records["burst-1"]
    assert unread.id == str(bad["id"]) and dict(unread.labels) == FLEET_LABELS
    assert unread.created_at == datetime.fromisoformat(bad["created"])
    assert unread.status == "initializing" and unread.reported is Reported.UNKNOWN
    assert not unread.self_off and not unread.gone
    assert reason in unread.provider_read_error
    assert records["burst-2"].reported is Reported.ACTIVE
    assert records["burst-2"].provider_read_error is None


def test_a_server_read_by_id_or_relabelled_reads_its_create_action(api, provider):
    raw = api.add_server("burst-1", FLEET_LABELS)
    raw["status"] = "off"
    api.fail_create(raw["id"])

    record = provider.read_server(str(raw["id"]))
    relabelled = provider.set_labels(str(raw["id"]), {**FLEET_LABELS, PHASE_LABEL: "failed"})

    assert not isinstance(record, Gone)
    assert (record.reported, relabelled.reported) == (Reported.FAILED, Reported.FAILED)


def test_only_get_servers_by_id_answering_404_is_a_witness_of_gone(api, provider):
    """The optional action endpoint's404 leaves an unknown existing resource."""
    raw = api.add_server("burst-1", FLEET_LABELS)
    raw["status"] = "off"
    handle = api.handle

    def gone_before_its_actions(method, path, query, body):
        if path.endswith("/actions"):
            return 404, _error("not_found", f"server with ID '{raw['id']}' not found")
        return handle(method, path, query, body)

    api.handle = gone_before_its_actions
    record = provider.read_server(str(raw["id"]))
    assert not isinstance(record, Gone)
    assert record.reported is Reported.UNKNOWN and not record.self_off
    assert "not_found" in record.provider_read_error


# Through the CLI: the real adapter over FakeHetzner, and the probe stubbed
# with the fake world's, whose machines answer `cassini top --once` from a
# file: a server not in it reads unreachable. A permanent machine that reads
# whole stands beside the pool, so a look whose servers all read incomplete
# does not hold every deletion for a suspect controller (cassini-2i57.9).


def _probe_reads(tmp_path, monkeypatch, machines: dict[str, Any]) -> None:
    """The probe the command builds (fleet/context.py imports
    probe.CassiniProbe there) answers from `machines`, keyed by ssh alias,
    and the witness's reading."""
    from cassini.fleet import probe
    from cassini.fleet.fake import FakeProbe

    world = tmp_path / "probe-world.json"
    world.write_text(json.dumps({"machines": {**WITNESS_READS, **machines}}))
    monkeypatch.setattr(probe, "CassiniProbe", lambda *args, **kwargs: FakeProbe(world))


def _look(tmp_path, monkeypatch, command: str):
    """`cassini fleet <command> --json`: a dry run for reconcile."""
    return _fleet_cli(tmp_path, monkeypatch, command, "--json", machines=WITNESS)


def _machine(result, name: str) -> dict[str, Any]:
    assert result.exit_code == 0, result.output
    [found] = [m for m in json.loads(result.stdout)["machines"] if m["name"] == name]
    return found


def _decision(result, name: str) -> dict[str, Any]:
    assert result.exit_code == 0, result.output
    [found] = [d for d in json.loads(result.stdout)["decisions"] if d["name"] == name]
    return found


def _ago(age: timedelta) -> str:
    return (datetime.now(timezone.utc) - age).isoformat()


def _failed_create(api: FakeHetzner, age: timedelta, labels: dict[str, str] | None = None) -> dict[str, Any]:
    """burst-1, `age` old, off and never started: Hetzner failed its create."""
    raw = api.add_server("burst-1", {**FLEET_LABELS, **(labels or {})}, created=_ago(age))
    raw["status"] = "off"
    api.fail_create(raw["id"])
    return raw


def test_a_failed_create_reads_failed_and_goes_to_the_gate_with_no_copy_only_if_its_box_reads_empty(
    api, tmp_path, monkeypatch
):
    """The acceptance. Young, never read, no launch record: the page's case
    2, so the gate may skip the copy once it reads the box empty. Before
    this, the server read `off`, and waited the unreachable timeout."""
    _failed_create(api, timedelta(minutes=5))
    _probe_reads(tmp_path, monkeypatch, {})

    machine = _machine(_look(tmp_path, monkeypatch, "status"), "burst-1")
    verdict = _decision(_look(tmp_path, monkeypatch, "reconcile"), "burst-1")["verdict"]

    assert (machine["phase"], machine["provider_status"]) == ("failed", "off")
    assert (verdict["action"], verdict["rule"], verdict["no_copy_if_empty"]) == ("delete", "failed", True), verdict


def test_a_failed_create_once_read_is_copied_first(api, tmp_path, monkeypatch):
    """A seen-at says a look once read the server whole: it may hold
    results, so no route skips the copy."""
    _failed_create(api, timedelta(minutes=30), {SEEN_AT_LABEL: stamp(datetime.now(timezone.utc))})
    _probe_reads(tmp_path, monkeypatch, {})

    verdict = _decision(_look(tmp_path, monkeypatch, "reconcile"), "burst-1")["verdict"]

    assert (verdict["action"], verdict["rule"]) == ("delete", "failed"), verdict
    assert (verdict["archive_first"], verdict["snapshot_fallback"], verdict["no_copy_if_empty"]) == (True, True, False)


@pytest.mark.parametrize(
    ("recorded", "no_copy_if_empty"),
    [
        # Active, and every phase a server goes to after it: a sign of a
        # past complete reading.
        ("active", False),
        ("off", False),
        ("reclaimed", False),
        ("deleting", False),
        ("gone", False),
        # A record this version cannot read may block, never enable.
        ("a-phase-this-version-cannot-read", False),
        # The phases a create reaches before any reading leave case 2 open.
        ("booting", True),
        ("failed", True),
    ],
)
def test_a_failed_create_whose_recorded_phase_shows_a_past_reading_is_copied_first(
    api, tmp_path, monkeypatch, recorded, no_copy_if_empty
):
    """A recorded label may block the no-copy route and never enable it: a
    cassini.phase past booting is a sign of a past complete reading, though
    its seen-at is gone, and a failure after booting never goes without a
    copy (the page's operation-failed). Young, never stamped seen-at, and no
    launch record: only the recorded phase tells these apart."""
    _failed_create(api, timedelta(minutes=5), {PHASE_LABEL: recorded})
    _probe_reads(tmp_path, monkeypatch, {})

    verdict = _decision(_look(tmp_path, monkeypatch, "reconcile"), "burst-1")["verdict"]

    assert (verdict["action"], verdict["rule"], verdict["archive_first"]) == ("delete", "failed", True), verdict
    assert verdict["no_copy_if_empty"] is no_copy_if_empty, verdict


def test_a_server_a_failed_create_left_running_and_reachable_reads_as_its_reading_gives(api, tmp_path, monkeypatch):
    """Running, and read whole: active and idle, never failed, and nothing
    deletes it on the create's account. Its actions are not asked."""
    raw = api.add_server("burst-1", FLEET_LABELS, created=_ago(timedelta(minutes=5)))
    api.fail_create(raw["id"])
    _probe_reads(tmp_path, monkeypatch, {"fleet-burst-1": IDLE})

    machine = _machine(_look(tmp_path, monkeypatch, "status"), "burst-1")
    verdict = _decision(_look(tmp_path, monkeypatch, "reconcile"), "burst-1")["verdict"]

    assert (machine["phase"], machine["capacity"], machine["provider_status"]) == ("active", "idle", "running"), machine
    assert (verdict["action"], verdict["rule"]) == ("keep", "idle"), verdict
    assert api.calls("GET", f"/servers/{raw['id']}/actions") == []


def test_a_server_a_failed_create_left_running_but_unread_is_unread(api, tmp_path, monkeypatch):
    """Running, and not read: unread, whose recorded phase stands and whose
    deadline keeps running; never failed."""
    raw = api.add_server("burst-1", FLEET_LABELS, created=_ago(timedelta(minutes=5)))
    api.fail_create(raw["id"])
    _probe_reads(tmp_path, monkeypatch, {"fleet-burst-1": {"unreachable": "ssh: connect timed out"}})

    machine = _machine(_look(tmp_path, monkeypatch, "status"), "burst-1")
    verdict = _decision(_look(tmp_path, monkeypatch, "reconcile"), "burst-1")["verdict"]

    assert machine["phase"] == "unread", machine
    assert verdict["rule"] != "failed", verdict


# --- live, read-only ----------------------------------------------------------


@pytest.mark.network
@pytest.mark.skipif(
    not (os.environ.get("HCLOUD_TOKEN") and os.environ.get("CASSINI_FLEET_LIVE") == "1"),
    reason="live Hetzner Cloud test: set HCLOUD_TOKEN and CASSINI_FLEET_LIVE=1",
)
def test_live_listing_reads_hetzner_and_changes_nothing(monkeypatch):
    """One read against the real API: the fleet's own selector, nothing
    written. Every server it returns carries the fleet label."""
    from cassini.fleet import hetzner

    monkeypatch.delenv("HCLOUD_ENDPOINT", raising=False)
    servers = hetzner.from_environment().list_servers(EPHEMERAL_SELECTOR)
    for server in servers:
        assert server.labels.get(FLEET_LABEL) == "ephemeral"
        assert server.id.isdigit() and server.created_at.tzinfo is not None


def test_successful_label_put_is_not_failed_by_optional_action_read(api, provider):
    raw = api.add_server("burst-1", FLEET_LABELS)
    raw["status"] = "off"
    handle = api.handle

    def refuse_actions(method, path, query, body):
        if path.endswith("/actions"):
            return 503, _error("unavailable", "action history failed after PUT")
        return handle(method, path, query, body)

    api.handle = refuse_actions
    wanted = {**FLEET_LABELS, "test.changed": "yes"}
    updated = provider.set_labels(str(raw["id"]), wanted)
    assert dict(updated.labels) == wanted and api.servers[raw["id"]]["labels"] == wanted
    assert len(api.calls("PUT", f"/servers/{raw['id']}")) == 1
    assert updated.reported is Reported.UNKNOWN and not updated.self_off
    assert "unavailable" in updated.provider_read_error


def test_partial_provider_read_has_a_specific_cli_diagnostic(api, tmp_path, monkeypatch):
    raw = api.add_server("burst-1", FLEET_LABELS)
    raw["status"] = "initializing"
    good = api.add_server("burst-2", FLEET_LABELS)
    good["status"] = "running"
    handle = api.handle

    def refuse_actions(method, path, query, body):
        if path.endswith(f"/servers/{raw['id']}/actions"):
            return 503, _error("unavailable", "one resource action read failed")
        return handle(method, path, query, body)

    api.handle = refuse_actions
    _probe_reads(tmp_path, monkeypatch, {})
    result = _look(tmp_path, monkeypatch, "status")
    report = json.loads(result.stdout)
    assert result.exit_code == 0 and all(p["error"] is None for p in report["pools"])
    records = {r["name"]: r for r in report["machines"]}
    assert "unavailable" in records["burst-1"]["provider_read_error"]
    assert records["burst-2"]["provider_read_error"] is None
    rendered = _fleet_cli(tmp_path, monkeypatch, "status", machines=WITNESS)
    assert "provider metadata unreadable" in rendered.stdout and "unavailable" in rendered.stdout
