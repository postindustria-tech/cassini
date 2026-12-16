"""In-memory adapters, selected by `CASSINI_FLEET_FAKE=<path>`.

The path names a JSON file that describes the world the fake adapters report:

    {
      "machines": {
        "worker-a-vm": {"top_once": { ...cassini top --once JSON... }},
        "worker-vm": {"unreachable": "ssh: connect timed out"},
        "example-c-vm": {"raises": "[Errno 35] Resource temporarily unavailable"},
        "fleet-burst-1": {"top_once": { ... }}
      },
      "servers": [
        {"id": "101", "name": "burst-1", "server_type": "ccx63",
         "location": "hel1", "status": "running",
         "created_at": "2026-11-22T10:00:00+00:00",
         "labels": {"cassini.fleet": "ephemeral", "cassini.pool": "burst"}}
      ],
      "out_of_stock": [["ccx63", "hel1"]],
      "archive": {"fail": {"burst-1": "rsync exited 255: ssh: timed out"}},
      "images": [
        {"id": "9001", "description": "cassini-box", "ready": true,
         "created_at": "2026-11-22T09:00:00+00:00",
         "labels": {"cassini.fleet": "image", "cassini.pool": "burst"}}
      ],
      "boot_statuses": ["initializing", "running", "off"],
      "snapshot_fail": "image quota exceeded",
      "snapshot_ready": false,
      "no_capacity": ["spot"],
      "create_errors": {"burst": "server limit reached"},
      "list_errors": {"burst": "HTTP 503"},
      "image_list_errors": {"burst": "HTTP 503"}
    }

The service builds one FakeProvider per pool (cassini-9rx5.18), of the
pool's own provider kind. A server's `provider` ("hetzner" when absent) says
which provider holds it, and a provider lists, labels, and deletes only its
own: an AWS pool served by the Hetzner adapter would find nothing. Each
create records the `provider`, `market`, and `pool` it went to; a bake's
builder (create_builder, cassini-9rx5.39) also `builder: true`, and on AWS
`market: on-demand` and `shutdown: stop`, as aws.py launches one. An image's
`provider` works the same way, and a snapshot records the one that took it.
The last four keys act on one pool by name: every create there is
OutOfCapacity (`no_capacity`) or a ProviderError with that reason
(`create_errors`), or its server listing (`list_errors`) or image listing
(`image_list_errors`) fails with that reason.

A server's `status` is in its own provider's words, and an EC2 one may carry
EC2's StateReason code as `reason`; FakeProvider maps them as fleet/aws.py
and fleet/hetzner.py do, each kind by its own table (cassini-2i57.23). A
Hetzner server may carry its create Action's status as `create_action`:
`"error"` makes it failed as fleet/hetzner.py reads one, unless its status
is running, deleting, or gone (phases.failed_create, cassini-2i57.37). A
server it creates answers its provider's booting word and lists as
`running` from then on. `read_server` answers a server by id, or Gone when
the world holds none of that provider's; an id under `read_errors` fails
with that reason, no witness either way.

The image keys serve `cassini fleet bake` (cassini-9rx5.6). `boot_statuses`
are the statuses a server created from then on reports on successive
listings, the last one sticking: a builder that boots, runs its cloud-init,
and powers itself off. `snapshot_fail` makes every snapshot refused with that
reason, and `snapshot_ready: false` leaves every new snapshot unfinished.
An image with `"failed": true` is one the provider gave up writing
(cassini-9rx5.20): never ready, whatever its `ready` says; a test sets it
between commands, as the provider would. One neither ready nor failed is
being written, as EC2's `pending` and Hetzner's `creating` are, unless it
says `"writing": false`: then it is in a state the adapters map to none of
the three, such as a disabled AMI (cassini-2i57.27). Every create is also appended to
`created`, with its user_data as the provider received it except for the
credentials it carries, which are cut out: the Tailscale auth key
(`REDACTED`) and, for a Hetzner pool, the token its idle guard deletes the
server with (`REDACTED_TOKEN`). When a file holding one cannot be read to
find it, or a Hetzner pool names no token file, the user_data is withheld
whole. A create's `image_id` is the image its `image` resolves to: an id, or
the newest ready image with that description.

`machines` is keyed by ssh alias, the name the probe reaches a machine by,
and read at each reading, as a real probe reads the machine as it is now. A
machine that says `raises` makes the probe raise OSError with that text: a
probe breaking its port's promise, which the fleet's read side must survive
(inventory.observe, cassini-2i57.5), and takes as a failure in the
controller; `unreachable`, and a machine missing from `machines`, fail on
the way (cassini-2i57.9).

`"boxes": true` gives every machine a box whose run slots the probe reads as
the real one does (probe.with_slots, cassini-2i57.25): this branch's
cassini/slots.py piped to `python3 -` over runtime._run_remote, which a test
stands its boxes in for (tests/fleet_box.py). Without it no machine has a
slot taken, and no box is asked.

fleet/context.py is the one production module that builds these, when
`CASSINI_FLEET_FAKE` names a world (FAKE_ENV), and hands FakeProvider the
command's credential reader, so the fake cuts each credential out of the
user_data it records with the very reader production uses.

FakeProvider refuses what both adapters refuse (cassini-2i57.9): a create
whose name a server of its provider already carries (ProviderError, so the
request moves to the next pool), and a delete of anything but what the
delete gate condemned (ports.Condemned; a plain id is a TypeError).

FakeProvider and FakeArchiver write every mutation back to the file, so a
CLI-level test can assert which servers a command created, deleted, or
archived, and in what order (`events`). Tests drive the real CLI against
this world, so they exercise the same service, domain, and parser as a live
command. A machine missing from `machines` reads as unreachable, never
as idle.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cassini.fleet.archive import destination
from cassini.fleet.credentials import Credentials, CredentialUnreadable
from cassini.fleet.domain import (
    EPHEMERAL_SELECTOR,
    CloudServer,
    FailedAt,
    Machine,
    Observation,
    Pool,
    Provider,
    ServerRequest,
    parse_top_once,
)
from cassini.fleet.fence import SlotFence
from cassini.fleet.phases import Reported, failed_create
from cassini.fleet.ports import (
    ArchiveEntry,
    ArchiveFailed,
    CloudImage,
    Condemned,
    FenceReading,
    FenceRefused,
    Gone,
    OutOfCapacity,
    ProviderError,
    RecoveredIngestion,
    SupervisorSource,
    condemned_id,
    newest,
)
from cassini.fleet.probe import with_slots

FAKE_ENV = "CASSINI_FLEET_FAKE"
# What stands in a recorded user_data for the Tailscale auth key, and for
# the Hetzner token.
REDACTED = "<the Tailscale auth key, redacted by the fake provider>"
REDACTED_TOKEN = "<the Hetzner token, redacted by the fake provider>"


class WorldSupervisorBuild:
    """`SupervisorBuild` over the world file: record the bake's ask.

    A test scripts a failure with `supervisor_build_error` and reads the ask
    from `events`: `supervisor-build <host> <fingerprint>`, the same shape as
    every fake event. No image is built.
    """

    def __init__(self, world: Path) -> None:
        self.world = world

    def build(
        self,
        host: str,
        source: SupervisorSource,
        *,
        timeout_s: float,
        check_builder: Callable[[], None] | None = None,
    ) -> str | None:
        _ = timeout_s, check_builder
        try:
            state = json.loads(self.world.read_text())
        except (OSError, ValueError):
            state = {}
        failure = state.get("supervisor_build_error")
        if failure is not None:
            return str(failure)
        state.setdefault("events", []).append(f"supervisor-build {host} {source.fingerprint}")
        self.world.write_text(json.dumps(state, indent=2))
        return None


class FakeProbe:
    """`MachineProbe` that answers from the world file, read at each
    reading, and with `"boxes": true` from each machine's box as well."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def observe(self, machine: Machine) -> Observation:
        world = json.loads(self._path.read_text())
        entry = world.get("machines", {}).get(machine.ssh_alias)
        if entry is None:
            return Observation(complete=False, error="not in the fake world", failed_at=FailedAt.TRANSPORT)
        if "raises" in entry:
            raise OSError(str(entry["raises"]))
        if "unreachable" in entry:
            return Observation(complete=False, error=str(entry["unreachable"]), failed_at=FailedAt.TRANSPORT)
        reading = parse_top_once(json.dumps(entry["top_once"]))
        return with_slots(machine, reading) if world.get("boxes") else reading


class FakeFence:
    """`MachineFence` over each machine's box when the world says
    `"boxes": true`: the real one (fleet/fence.py), the slot script piped
    over runtime._run_remote, which a test stands its boxes in for
    (tests/fleet_box.py). Without boxes no machine has a box to fence: the
    fence holds, and the last reading finds nothing taken, as the probe
    then reads no slot (cassini-2i57.9)."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._box = SlotFence()

    def _boxed(self) -> bool:
        return bool(json.loads(self._path.read_text()).get("boxes"))

    def take(self, machine: Machine, op: str, ttl_s: int) -> FenceRefused | None:
        return self._box.take(machine, op, ttl_s) if self._boxed() else None

    def last_reading(self, machine: Machine, op: str) -> FenceReading:
        return self._box.last_reading(machine, op) if self._boxed() else FenceReading()

    def release(self, machine: Machine, op: str) -> str | None:
        return self._box.release(machine, op) if self._boxed() else None

    def vacancy(self, machine: Machine) -> str | None:
        """Without boxes, no machine has a box to hold anything: it reads
        empty, as the probe then reads no slot taken."""
        return self._box.vacancy(machine) if self._boxed() else None


def _matches(labels: Mapping[str, str], selector: str) -> bool:
    """Equality selectors joined by commas, the subset the fleet uses."""
    for term in filter(None, (t.strip() for t in selector.split(","))):
        key, _, value = term.partition("=")
        if labels.get(key) != value:
            return False
    return True


# Each provider kind's words, in the rows of the fleet's provider mapping
# (docs/architecture/fleet-state.md, cassini-2i57.23), as fleet/hetzner.py
# and fleet/aws.py map them: the fake world holds a server's status in its
# own provider's words, an EC2 one with its StateReason code under
# `reason`. Two shorthands from before the mapping stay, for the worlds
# that use them: `reclaimed` (any kind: a reclaim the provider names, on a
# server it is deleting) and, for EC2, `off` (stopped by its own operating
# system). A third, `failed` (any kind), stands for a failure the provider
# reports beside its status: Azure's provisioning state Failed, which no
# adapter maps yet, and for a Hetzner server its create Action in `error`,
# which a world also says as `create_action` (_HETZNER_CREATE_ERROR) beside
# the status hetzner.py reads it with. A word with no row is unknown.
_HETZNER = {
    "initializing": Reported.BOOTING,
    "starting": Reported.BOOTING,
    "running": Reported.ACTIVE,
    "off": Reported.OFF,
    "deleting": Reported.DELETING,
    "stopping": Reported.UNKNOWN,
    "migrating": Reported.UNKNOWN,
    "rebuilding": Reported.UNKNOWN,
    "unknown": Reported.UNKNOWN,
    "reclaimed": Reported.DELETING,
    "failed": Reported.FAILED,
}
_EC2 = {
    "pending": Reported.BOOTING,
    "running": Reported.ACTIVE,
    "shutting-down": Reported.DELETING,
    "terminated": Reported.GONE,
    "stopping": Reported.UNKNOWN,
    "stopped": Reported.OFF,
    "off": Reported.OFF,
    "reclaimed": Reported.DELETING,
    "failed": Reported.FAILED,
}
_EC2_SPOT_RECLAIMED = frozenset({"Server.SpotInstanceTermination", "Server.SpotInstanceShutdown"})
_EC2_OWN_SHUTDOWN = "Client.InstanceInitiatedShutdown"
# A Hetzner create Action's status when Hetzner ended the create in error
# (hcloud 2.27.0 actions/domain.py:45, `STATUS_ERROR = "error"`).
_HETZNER_CREATE_ERROR = "error"
# What a server just created reports, and what it lists as from then on
# unless `boot_statuses` says otherwise: its provider's words for booting
# and for running.
_BOOTING_WORD = {Provider.HETZNER.value: "initializing", Provider.AWS.value: "pending"}
_RUNNING_WORD = "running"


def _server(raw: dict[str, Any]) -> CloudServer:
    status = raw.get("status", _RUNNING_WORD)
    reason = raw.get("reason")
    aws = raw.get("provider", Provider.HETZNER.value) == Provider.AWS.value
    reported = (_EC2 if aws else _HETZNER).get(status, Reported.UNKNOWN)
    if aws:
        self_off = status == "off" or (reported is Reported.OFF and reason == _EC2_OWN_SHUTDOWN)
        reclaimed = status == "reclaimed" or reason in _EC2_SPOT_RECLAIMED
    else:
        if raw.get("create_action") == _HETZNER_CREATE_ERROR:
            reported = failed_create(reported)
        self_off = reported is Reported.OFF
        reclaimed = status == "reclaimed"
    return CloudServer(
        id=str(raw["id"]),
        name=raw["name"],
        server_type=raw["server_type"],
        location=raw["location"],
        status=status,
        created_at=datetime.fromisoformat(raw["created_at"]),
        labels=dict(raw.get("labels", {})),
        ipv4=raw.get("ipv4"),
        hourly_price_eur=raw.get("hourly_price_eur"),
        reported=reported,
        reclaimed=reclaimed,
        self_off=self_off,
    )


def _image(raw: dict[str, Any]) -> CloudImage:
    failed = bool(raw.get("failed", False))
    ready = bool(raw.get("ready", True)) and not failed
    return CloudImage(
        id=str(raw["id"]),
        description=raw.get("description", ""),
        created_at=datetime.fromisoformat(raw["created_at"]),
        labels=dict(raw.get("labels", {})),
        ready=ready,
        failed=failed,
        writing=bool(raw.get("writing", True)) and not ready and not failed,
    )


def _resolve(images: list[dict[str, Any]], image: str) -> str | None:
    """The image a create boots from, as hetzner.py resolves it: an id, or
    the newest ready image with that description (ports.newest, the one
    ordering rule); None for a name only the provider's own catalogue knows
    (a system image)."""
    if image.isdigit():
        return image
    matching = [_image(raw) for raw in images if raw.get("description") == image]
    newest_ready = newest([i for i in matching if i.ready])
    return newest_ready.id if newest_ready is not None else None


def _secret(credentials: Credentials, source: str | None) -> str:
    """What a credential holds, read by the command's own reader
    (credentials.Credentials.read, the one production uses); "" when it
    names none or cannot be read."""
    try:
        return credentials.read(source, "a credential") if source else ""
    except CredentialUnreadable:
        return ""


def _redacted(user_data: str | None, secrets: Mapping[str, str | None], credentials: Credentials) -> str | None:
    """`user_data` with each credential's contents replaced by the text
    standing in for it, for the world file, which a test prints and keeps.
    Withheld whole when one cannot be read: the text might hold it."""
    if user_data is None:
        return None
    for stand_in, source in secrets.items():
        secret = _secret(credentials, source)
        if not secret:
            return "<user_data withheld: a credential of the pool could not be read to cut it out>"
        user_data = user_data.replace(secret, stand_in)
    return user_data


class FakeProvider:
    """`CloudMutator` over the world file's `servers` list, as the provider
    that serves `pool` (a Hetzner one when None). `credentials` reads
    what the pool's cloud-init carries, to cut it out of what is recorded;
    a reader of files only when None."""

    def __init__(self, path: Path, pool: Pool | None = None, credentials: Credentials | None = None) -> None:
        self._path = path
        self._credentials = credentials or Credentials()
        self._pool = pool.name if pool is not None else None
        self._kind = pool.provider.value if pool is not None else Provider.HETZNER.value
        self._market = pool.aws.market.value if pool is not None and pool.aws is not None else None
        # Each credential the pool's cloud-init carries, by the text that
        # stands in for it: the auth key, and a Hetzner pool's token
        # (cassini-9rx5.23; an AWS server gets none).
        self._secrets: dict[str, str | None] = {REDACTED: pool.tailscale_authkey_file if pool is not None else None}
        if pool is None or pool.provider is Provider.HETZNER:
            self._secrets[REDACTED_TOKEN] = pool.token_file if pool is not None else None

    def _load(self) -> dict[str, Any]:
        world: dict[str, Any] = json.loads(self._path.read_text())
        world.setdefault("servers", [])
        return world

    def _save(self, world: dict[str, Any]) -> None:
        self._path.write_text(json.dumps(world, indent=2))

    def _own(self, raw: dict[str, Any]) -> bool:
        return raw.get("provider", Provider.HETZNER.value) == self._kind

    def _knob(self, world: dict[str, Any], key: str) -> Any:
        """This pool's entry under one of the per-pool world keys, or None."""
        knob = world.get(key) or {}
        if self._pool is None:
            return None
        if isinstance(knob, list):
            return True if self._pool in knob else None
        return knob.get(self._pool)

    def list_servers(self, label_selector: str) -> list[CloudServer]:
        world = self._load()
        failure = self._knob(world, "list_errors")
        if failure is not None:
            raise ProviderError(str(failure))
        listed = [s for s in world["servers"] if self._own(s) and _matches(s.get("labels", {}), label_selector)]
        # A provider-wide orphan report does not poll a configured pool's
        # simulated boot sequence.
        if label_selector == EPHEMERAL_SELECTOR:
            return [_server(s) for s in listed]
        booting = [s for s in listed if s.get("boot")]
        for raw in booting:
            # The next status of a server going through `boot_statuses`.
            raw["status"] = raw["boot"].pop(0)
            if not raw["boot"]:
                del raw["boot"]
        if booting:
            self._save(world)
        return [_server(s) for s in listed]

    def read_server(self, server_id: str, created_at: datetime | None = None) -> CloudServer | Gone:
        """One server of this provider by id: its record, or Gone when the
        world holds none, as Hetzner's GET /servers/{id} answers 404
        (cassini-2i57.23). An id under `read_errors` fails with that reason
        instead: no witness. A read by id moves no server through
        `boot_statuses`; only a listing does."""
        world = self._load()
        failure = (world.get("read_errors") or {}).get(server_id)
        if failure is not None:
            raise ProviderError(f"read server {server_id}: {failure}")
        for raw in world["servers"]:
            if str(raw["id"]) == server_id and self._own(raw):
                return _server(raw)
        if self._kind == Provider.AWS.value and (
            created_at is None or datetime.now(timezone.utc) - created_at <= timedelta(hours=1)
        ):
            # As aws.read_server: EC2's NotFound is a witness only for an
            # instance created over an hour ago.
            raise ProviderError(f"read server {server_id}: NotFound for an instance under an hour old: not a witness")
        return Gone(server_id, f"the fake {self._kind} provider holds no server {server_id}")

    def create_server(self, request: ServerRequest) -> CloudServer:
        return self._create(request, builder=False)

    def create_builder(self, request: ServerRequest) -> CloudServer:
        """As aws.py and hetzner.py make the bake's builder (cassini-9rx5.39):
        an AWS one on-demand whatever the pool's market, from the template
        that stops on shutdown; a Hetzner one as any server. The record says
        `builder` and, for AWS, the `shutdown` behavior it launched with."""
        return self._create(request, builder=True)

    def _create(self, request: ServerRequest, *, builder: bool) -> CloudServer:
        aws = self._kind == Provider.AWS.value
        market = "on-demand" if builder and aws else self._market
        world = self._load()
        if self._knob(world, "no_capacity"):
            raise OutOfCapacity(f"no {market or self._kind} capacity in pool {self._pool}")
        failure = self._knob(world, "create_errors")
        if failure is not None:
            raise ProviderError(f"create server {request.name!r}: {failure}")
        taken = [str(s["id"]) for s in world["servers"] if self._own(s) and s.get("name") == request.name]
        if taken:
            # Both adapters refuse a name in use: Hetzner server-side
            # (uniqueness_error), aws.py before it asks EC2
            # (_refuse_a_name_already_live). The review's TQ-09.
            raise ProviderError(f"create server {request.name!r}: the name is taken by server {', '.join(taken)}")
        refused = {tuple(pair) for pair in world.get("out_of_stock", [])}
        for server_type in request.server_types:
            for location in request.locations:
                if (server_type, location) in refused:
                    continue
                next_id = 1 + max((int(s["id"]) for s in world["servers"]), default=100)
                raw: dict[str, Any] = {
                    "id": str(next_id),
                    "name": request.name,
                    "server_type": server_type,
                    "location": location,
                    "status": _BOOTING_WORD[self._kind],
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "labels": dict(request.labels),
                    "image": request.image,
                    "image_id": _resolve(world.get("images", []), request.image),
                    "provider": self._kind,
                }
                answer = _server(raw)
                if world.get("boot_statuses"):
                    raw["boot"] = list(world["boot_statuses"])
                else:
                    # Booting in the create's answer, as both providers
                    # answer one, and running in every listing after it
                    # (cassini-2i57.23: a booting server offers no
                    # capacity): the world says otherwise by setting it.
                    raw["status"] = _RUNNING_WORD
                world["servers"].append(raw)
                record: dict[str, Any] = {
                    **{k: v for k, v in raw.items() if k != "boot"},
                    # What the create answered.
                    "status": answer.status,
                    "ssh_keys": list(request.ssh_keys),
                    "firewalls": list(request.firewalls),
                    "market": market,
                    "pool": self._pool,
                    "user_data": _redacted(request.user_data, self._secrets, self._credentials),
                }
                if builder:
                    record["builder"] = True
                    if aws:
                        record["shutdown"] = "stop"
                world.setdefault("created", []).append(record)
                self._save(world)
                return answer
        raise OutOfCapacity(f"no stock for {request.server_types} in {request.locations}")

    def set_labels(self, server_id: str, labels: Mapping[str, str]) -> CloudServer:
        world = self._load()
        for raw in world["servers"]:
            if str(raw["id"]) == server_id and self._own(raw):
                raw["labels"] = dict(labels)
                self._save(world)
                return _server(raw)
        raise KeyError(server_id)

    def delete_server(self, condemned: Condemned) -> None:
        # What the delete gate condemned, as both adapters take it; a plain
        # id is refused before the world is touched (cassini-2i57.9).
        server_id = condemned_id(condemned)
        world = self._load()
        if any(str(s["id"]) == server_id and not self._own(s) for s in world["servers"]):
            # Another provider's server: this one holds no such id, which a
            # delete takes as already gone, and nothing changes.
            return
        world["servers"] = [s for s in world["servers"] if str(s["id"]) != server_id]
        world.setdefault("deleted", []).append(server_id)
        world.setdefault("events", []).append(f"delete {server_id}")
        self._save(world)

    def snapshot_server(self, server_id: str, description: str, labels: Mapping[str, str]) -> CloudImage:
        world = self._load()
        if not any(str(s["id"]) == server_id and self._own(s) for s in world["servers"]):
            raise ProviderError(f"snapshot server {server_id}: no such server")
        if world.get("snapshot_fail"):
            raise ProviderError(f"snapshot server {server_id}: {world['snapshot_fail']}")
        images = world.setdefault("images", [])
        next_id = 1 + max((int(i["id"]) for i in images if str(i["id"]).isdigit()), default=9000)
        raw = {
            "id": str(next_id),
            "description": description,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "labels": dict(labels),
            "ready": bool(world.get("snapshot_ready", True)),
            "from_server": server_id,
            "provider": self._kind,
        }
        images.append(raw)
        world.setdefault("events", []).append(f"snapshot {server_id}")
        self._save(world)
        return _image(raw)

    def list_images(self, label_selector: str) -> list[CloudImage]:
        world = self._load()
        failure = self._knob(world, "image_list_errors")
        if failure is not None:
            raise ProviderError(str(failure))
        return [
            _image(i) for i in world.get("images", []) if self._own(i) and _matches(i.get("labels", {}), label_selector)
        ]

    def delete_image(self, image_id: str) -> None:
        world = self._load()
        if any(str(i["id"]) == image_id and not self._own(i) for i in world.get("images", [])):
            # Another provider's image: this one holds no such id.
            return
        world["images"] = [i for i in world.get("images", []) if str(i["id"]) != image_id]
        world.setdefault("events", []).append(f"delete-image {image_id}")
        self._save(world)


class FakeArchiver:
    """`Archiver` over the world file's `archive` entry.

    `{"archive": {"fail": {"burst-1": "rsync exited 255: ..."}}}` makes the
    copy of that server fail with that reason. Every attempt is written back:
    a completed copy is appended to `archived`, a failed one is recorded in
    `archive_failures` (and cleared by a later completed copy), so a test sees
    what a command copied, in what order relative to `deleted`.
    """

    def __init__(self, path: Path, root: Path) -> None:
        self._path = path
        self._root = root

    def _load(self) -> dict[str, Any]:
        world: dict[str, Any] = json.loads(self._path.read_text())
        return world

    def _save(self, world: dict[str, Any]) -> None:
        self._path.write_text(json.dumps(world, indent=2))

    def recover_staging(self, now: datetime) -> RecoveredIngestion:
        return RecoveredIngestion()

    def ingest(self, machine: Machine, now: datetime, *, final: bool = False) -> tuple[str, ...]:
        world = self._load()
        reason = world.get("archive", {}).get("ingest_fail", {}).get(machine.name)
        if reason is not None:
            raise ArchiveFailed(reason)
        world.setdefault("ingested", []).append(machine.name)
        self._save(world)
        return ()

    def entry_name(self, machine: Machine) -> str:
        """The rsync archive's own naming rule (archive.destination), spelled
        out by the same function: the fake keeps the port's promise
        (cassini-2i57.16), or a CLI test would pass while the real archive
        named its entries differently (the review's A11)."""
        return destination(self._root, machine).name

    def preservation_location(self, machine: Machine) -> str:
        return str(self._root)

    def archive(self, machine: Machine, now: datetime) -> str:
        world = self._load()
        server_id = machine.server.id if machine.server is not None else None
        failures = world.setdefault("archive_failures", {})
        reason = world.get("archive", {}).get("fail", {}).get(machine.name)
        if reason is not None:
            failures[machine.name] = {"at": now.isoformat(timespec="seconds"), "reason": reason}
            self._save(world)
            raise ArchiveFailed(reason)
        failures.pop(machine.name, None)
        # The layout the rsync archive gives the real copy, by the port's own
        # naming rule (entry_name): one contract, whichever adapter copies
        # (cassini-2i57.16, the review's A11/DRY-16).
        dest = str(self._root / self.entry_name(machine))
        world.setdefault("archived", []).append(
            {"name": machine.name, "id": server_id, "alias": machine.ssh_alias, "dest": dest}
        )
        # The order of every mutation, so a test can assert the copy came first.
        world.setdefault("events", []).append(f"archive {server_id}")
        self._save(world)
        return dest

    def last_failure(self, machine: Machine) -> str | None:
        raw = self._load().get("archive_failures", {}).get(machine.name)
        return None if raw is None else f"the copy at {raw['at']} failed: {raw['reason']}"

    def entries(self) -> tuple[ArchiveEntry, ...]:
        """None: this archive copies nothing, so it holds nothing for
        retention to remove. Retention is tested over the rsync archive
        (tests/test_fleet_archive_results.py)."""
        return ()

    def remove(self, entry: ArchiveEntry) -> bool:
        return True
