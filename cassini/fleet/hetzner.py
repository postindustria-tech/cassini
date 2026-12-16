"""The Hetzner Cloud adapter: `ports.CloudMutator` over the official SDK.

The only module that imports `hcloud` (tests/test_import_boundaries.py), so
a second provider or a fake replaces this one file. Every successful method
reads or writes Hetzner itself. The composition root supplies a shared local
quota cooldown; a refused call raises without consulting cached facts.
Ordinary read-side metadata coalescing lives in listing_store.py; the provider's
listing is the fleet's only record of which temporary servers exist
(docs/architecture/fleet.md, "Sources of truth").

Every SDK call below names the hcloud 2.27.0 source it relies on. The API's
error codes are not in the Python SDK; they are cited from hcloud-go's
`hcloud/error.go` at v2.53.0 (commit 053bbefa5a93), the list Hetzner
maintains, and the stock fall-through and idempotent delete follow Hetzner's
own autoscaler, fleeting-plugin-hetzner
(`internal/instancegroup/handler_server.go` at be7b4ce9e406).
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from functools import wraps
from typing import Concatenate, ParamSpec, TypeVar

import hcloud
from hcloud.actions import ActionStatus, BoundAction
from hcloud.firewalls import Firewall
from hcloud.images import BoundImage, Image
from hcloud.locations import Location
from hcloud.server_types import BoundServerType, ServerType
from hcloud.servers import BoundServer, Server, ServerCreatePublicNetwork
from hcloud.ssh_keys import SSHKey

from cassini.fleet import ports
from cassini.fleet.billing import Charge, Resource, money, seconds
from cassini.fleet.domain import CloudServer, ServerRequest
from cassini.fleet.phases import FAILED_CREATE_ROWS, Reported, failed_create
from cassini.fleet.ports import (
    CloudImage,
    Condemned,
    Gone,
    OutOfCapacity,
    ProviderCooldown,
    ProviderError,
    ProviderRateLimited,
    Termination,
    condemned_id,
)

TOKEN_ENV = "HCLOUD_TOKEN"
# Points the SDK at another API endpoint. The hcloud CLI and the Terraform
# provider read the same variable, with the same trust: the token goes
# wherever it points. Tests point it at a local fake of the API.
ENDPOINT_ENV = "HCLOUD_ENDPOINT"

# (connect, read) seconds for each request. The SDK's default is no timeout at
# all (`Client.__init__(..., timeout: float | tuple[float, float] | None =
# None)`, _client.py:148), and one hung request would hang the cron
# controller with it. The SDK retries a timed-out request itself, up to 5
# times with jittered backoff capped at 60s (_client.py:359-362, 401-406).
_TIMEOUT_S = (10.0, 60.0)

# The refusals that mean "no stock for this type here", the only ones that
# make create_server try the next pair. hcloud-go error.go:27
# `ErrorCodeResourceUnavailable = "resource_unavailable" // Resource currently
# unavailable` and :45 `ErrorCodePlacementError = "placement_error" // An
# error during the placement occurred`. fleeting-plugin-hetzner continues to
# the next server type on resource_unavailable alone (handler_server.go:35),
# which Hetzner returns synchronously, HTTP 412, on POST /servers.
_STOCK_CODES = frozenset({"resource_unavailable", "placement_error"})
# hcloud-go error.go:20 `ErrorCodeNotFound = "not_found"`.
_NOT_FOUND = "not_found"
# Hetzner's server statuses, each in the row of the fleet's provider mapping
# it belongs to (docs/architecture/fleet-state.md, "Provider mapping",
# cassini-2i57.23): this adapter's one table, covering every status hcloud
# 2.27.0 lists (servers/domain.py:84-100, `STATUS_RUNNING` to
# `STATUS_UNKNOWN`). A status with no entry is unknown. `stopping`,
# `migrating` and `rebuilding` have no row on the page. A Hetzner server
# reports no reclaim: a Hetzner pool has no market. No status gives
# `failed`: the server's create Action in `error` does (_CREATE_SERVER,
# HetznerProvider._create_failed, cassini-2i57.37).
_STATUSES = {
    "initializing": Reported.BOOTING,
    "starting": Reported.BOOTING,
    "running": Reported.ACTIVE,
    "off": Reported.OFF,
    "deleting": Reported.DELETING,
    "stopping": Reported.UNKNOWN,
    "migrating": Reported.UNKNOWN,
    "rebuilding": Reported.UNKNOWN,
    "unknown": Reported.UNKNOWN,
}
# These known transitions say nothing about whether an earlier create failed.
# Reading old action history must not override a server currently moving or
# being rebuilt/stopped with a destructive failed-create witness.
_TRANSIENT_UNKNOWN = frozenset({"stopping", "migrating", "rebuilding"})
# hcloud-go error.go:28 `ErrorCodeUniquenessError = "uniqueness_error"`.
_NAME_TAKEN = "uniqueness_error"
# `Image.status`: "Whether the image can be used or if it's still being
# created Choices: `available`, `creating`" (images/domain.py:30-31); the
# API's own spec adds `unavailable`. `creating` is the one status still
# being written, the only one the fleet ages out (cassini-2i57.27);
# `unavailable`, and any status this version does not know, is neither
# written nor failed, so it is kept.
_IMAGE_AVAILABLE = "available"
_IMAGE_CREATING = "creating"
# Hetzner's image has no failed status, so a snapshot it gave up writing is
# told by its actions instead (cassini-9rx5.20): `ActionStatus =
# Literal["running", "success", "error"]` (actions/domain.py:21-25), and
# `Action.STATUS_ERROR = "error"` (actions/domain.py:45).
_ACTION_ERROR: ActionStatus = "error"
# The command of the Action a create starts (cassini-2i57.37). cloud.spec.json
# (info.version 1.0.0, retrieved 2026-11-23), POST /servers: "Creates a new
# Server. Returns preliminary information about the Server as well as an
# Action that covers progress of creation", and its 201 example names it:
# `"action": {"id": 1, "command": "create_server", "status": "running", ...}`.
# `command` is a free string there ("Command executed in the Action."), so
# the name rests on that example. The Action is read back through the
# server's own actions, GET /servers/{id}/actions: "Returns all Action
# objects for a Server", filtered by `status`, which "May be used multiple
# times. The response will only contain actions matching the specified
# statuses." A failed one "will contain details about the underlying error".
_CREATE_SERVER = "create_server"
# The only image type the fleet makes or lists. `ServersClient.create_image`
# takes "Choices: snapshot, backup" (servers/client.py:992-994), and
# `ImagesClient.get_all(type=...)` "Choices: system snapshot backup"
# (images/client.py:289-290).
_SNAPSHOT = "snapshot"


@contextmanager
def _calling(what: str) -> Iterator[None]:
    """Turn whatever the SDK raises into a ProviderError that names the call.

    `APIException(HCloudException)` carries the API's code and message
    (_exceptions.py:14-35; raised by ClientBase._read_response,
    _client.py:422-437). Transport failures arrive as `requests` exceptions,
    which subclass OSError (`class RequestException(IOError)`).
    """
    try:
        yield
    except (hcloud.HCloudException, OSError) as exc:
        if isinstance(exc, hcloud.APIException) and exc.code == "rate_limit_exceeded":
            # Provider messages can contain a token prefix. Never expose or persist it.
            raise ProviderRateLimited() from None
        raise ProviderError(f"{what}: {exc}") from exc


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _operation(
    *, changes: bool = False
) -> Callable[[Callable[Concatenate[HetznerProvider, _P], _R]], Callable[Concatenate[HetznerProvider, _P], _R]]:
    """Keep the official SDK, coordinating its final quota refusal locally."""

    def decorate(
        function: Callable[Concatenate[HetznerProvider, _P], _R],
    ) -> Callable[Concatenate[HetznerProvider, _P], _R]:
        @wraps(function)
        def guarded(self: HetznerProvider, *args: _P.args, **kwargs: _P.kwargs) -> _R:
            if self._cooldown is not None:
                self._cooldown.check()
            with self._changing() if changes and self._changing is not None else nullcontext():
                try:
                    return function(self, *args, **kwargs)
                except Exception as exc:
                    cause: BaseException | None = exc
                    while cause is not None:
                        if (
                            isinstance(cause, ProviderRateLimited)
                            or isinstance(cause, hcloud.APIException)
                            and cause.code == "rate_limit_exceeded"
                        ):
                            if self._cooldown is not None:
                                self._cooldown.limited()
                            raise ProviderRateLimited() from None
                        cause = cause.__cause__
                    raise

        return guarded

    return decorate


def _server_id(server_id: str) -> int:
    if not server_id.isdigit():
        raise ProviderError(f"{server_id!r} is not a Hetzner server id")
    return int(server_id)


def _cloud_image(image: BoundImage, failed: bool = False) -> CloudImage:
    """A Hetzner snapshot in the fleet's terms. `Image.created` is parsed
    tz-aware by the same isoparse as a server's (core/domain.py:47-50,
    images/domain.py:110); `status` is `available` once a server can boot
    from it, and `creating` while Hetzner writes it. `failed` is read from
    its actions (HetznerProvider._failed): an image Hetzner gave up writing
    still says `creating`, and is no longer being written."""
    if image.created is None:
        raise ProviderError(f"image {image.id} has no creation time in Hetzner's answer")
    ready = image.status == _IMAGE_AVAILABLE
    gave_up = failed and not ready
    return CloudImage(
        id=str(image.id),
        description=image.description or "",
        created_at=image.created.astimezone(timezone.utc),
        labels=dict(image.labels or {}),
        ready=ready,
        failed=gave_up,
        writing=image.status == _IMAGE_CREATING and not gave_up,
        billing_size_gb=str(image.image_size) if image.image_size is not None else None,
    )


def _hourly_price(server_type: BoundServerType | None, location: str) -> float | None:
    """The gross hourly price of the server's type in its own location: what
    this account is billed, VAT applied by Hetzner.

    `ServerType.prices` is the API's list of per-location price dicts
    (server_types/domain.py:33-34), each `{"location": ..., "price_hourly":
    {"net": ..., "gross": ...}, ...}` with decimal strings.
    """
    if server_type is None:
        return None
    for price in server_type.prices or ():
        if price.get("location") == location:
            try:
                return float(price["price_hourly"]["gross"])
            except (KeyError, TypeError, ValueError):
                return None
    return None


def _row(server: BoundServer) -> Reported:
    """The row of the provider mapping that the server's status alone gives
    (_STATUSES); unknown for a status with none."""
    return _STATUSES.get(server.status or "", Reported.UNKNOWN)


def _cloud_server(server: BoundServer, create_failed: bool = False) -> CloudServer:
    """A Hetzner server in the fleet's terms. `create_failed`: its create
    Action ended in error (HetznerProvider._create_failed), which makes the
    server failed unless its status puts it in the active, deleting, or
    gone row (phases.failed_create).

    BoundServer turns the response's `location`, `server_type` and
    `public_net` into BoundLocation, BoundServerType and PublicNetwork
    (servers/client.py:75-153); `Server.created` is parsed tz-aware by
    dateutil's isoparse (core/domain.py:47-50). Servers from a listing, a
    create, or an update are bound with complete=True, so reading them makes
    no further API call (core/client.py:117-126).
    """
    if server.created is None:
        raise ProviderError(f"server {server.id} has no creation time in Hetzner's answer")
    location = (server.location.name if server.location is not None else None) or ""
    server_type = server.server_type
    ipv4 = server.public_net.ipv4.ip if server.public_net is not None and server.public_net.ipv4 is not None else None
    # Hetzner's own word, and its row (_STATUSES). An `off` server powered
    # itself off as far as the fleet can tell: nothing the fleet does powers
    # a server off (cassini-2i57.23). One whose create failed never ran, so
    # it did not power itself off, and a bake never images it.
    status = server.status or ""
    row = _row(server)
    reported = failed_create(row) if create_failed else row
    return CloudServer(
        id=str(server.id),
        name=server.name or "",
        server_type=(server_type.name if server_type is not None else None) or "",
        location=location,
        status=status,
        created_at=server.created.astimezone(timezone.utc),
        labels=dict(server.labels or {}),
        ipv4=ipv4,
        hourly_price_eur=_hourly_price(server_type, location),
        reported=reported,
        self_off=reported is Reported.OFF,
    )


class HetznerProvider:
    """`CloudMutator` over one `hcloud.Client`."""

    def __init__(
        self,
        client: hcloud.Client,
        *,
        cooldown: ProviderCooldown | None = None,
        changed: Callable[[], AbstractContextManager[None]] | None = None,
        termination_clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._client = client
        self._cooldown, self._changing = cooldown, changed
        self._termination_clock = termination_clock or (lambda: datetime.now(timezone.utc))

    @_operation()
    def price_server(self, resource: Resource) -> tuple[Charge, ...]:
        """Net EUR tariff at terminal pricing, rounded up per billing month.

        hcloud2.27 has no typed pricing accessor; its public Client.request
        sends the documented GET /pricing and returns the wire dictionary.
        Missing products/currency are unpriced, never the listing's float.
        """
        if resource.ended_at is None or resource.ended_at <= resource.started_at:
            raise ProviderError("pricing requires a closed positive server lifetime")
        with _calling("price server " + resource.server_id):
            response = self._client.request("GET", "/pricing")
        try:
            pricing = response["pricing"]
            if pricing.get("currency") != "EUR":
                raise ValueError("Hetzner billing currency is not EUR")
            matches = [
                price
                for server_type in pricing["server_types"]
                if server_type["name"] == resource.server_type
                for price in server_type["prices"]
                if price["location"] == resource.location
            ]
            if len(matches) != 1:
                raise ValueError("no unique server type/location tariff")
            hourly = Decimal(matches[0]["price_hourly"]["net"])
            monthly = Decimal(matches[0]["price_monthly"]["net"])
            if not all(rate.is_finite() and rate >= 0 for rate in (hourly, monthly)):
                raise ValueError("invalid Hetzner price")
            out = []
            start = resource.started_at
            while start < resource.ended_at:
                following = (
                    start.replace(year=start.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
                    if start.month == 12
                    else start.replace(month=start.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0)
                )
                end = min(following, resource.ended_at)
                hours = (seconds(start, end) / 3600).to_integral_value(rounding=ROUND_CEILING)
                out.append(
                    Charge(
                        resource.key,
                        "compute",
                        start,
                        end,
                        money(min(monthly, hourly * hours)),
                        "EUR",
                        "started-hour-calendar-month-cap",
                        (("hourly-net", str(hourly)), ("monthly-net", str(monthly))),
                        provenance="Hetzner GET /pricing at terminal pricing; tariff history unavailable",
                        quoted_at=datetime.now(timezone.utc),
                        status="estimated",
                    )
                )
                start = end
            return tuple(out)
        except (KeyError, ValueError, TypeError, InvalidOperation) as exc:
            raise ProviderError(f"Hetzner pricing {resource.server_id}: {exc}") from exc

    @_operation()
    def list_servers(self, label_selector: str) -> list[CloudServer]:
        # `ServersClient.get_all(name=None, label_selector=None, status=None)
        # -> list[BoundServer]` (servers/client.py:585-606) reads every page,
        # 50 at a time, following meta.pagination.next_page
        # (core/client.py:28, 35-58). The selector goes to the API as is.
        with _calling(f"list servers ({label_selector})"):
            servers = self._client.servers.get_all(label_selector=label_selector)
            return [self._server(server) for server in servers]

    @_operation()
    def read_server(self, server_id: str, created_at: datetime | None = None) -> CloudServer | Gone:
        """One server by id: `ServersClient.get_by_id(id) -> BoundServer`
        sends GET /servers/{id} (servers/client.py:535-542). Its answer 404
        `not_found` is the page's witness of gone on Hetzner, whose reads do
        not lag its writes, so `created_at` does not matter here
        (cassini-2i57.23). Other failures of that primary read raise
        ProviderError. Failure of the optional create-Action read instead
        preserves this server's identity with UNKNOWN status and a diagnostic;
        GET /servers/{id}/actions, including its 404, never witnesses gone."""
        sid = _server_id(server_id)
        try:
            server = self._client.servers.get_by_id(sid)
        except hcloud.APIException as exc:
            if exc.code == _NOT_FOUND:
                return Gone(server_id, f"GET /servers/{sid} answered 404 {_NOT_FOUND}: {exc}")
            raise ProviderError(f"read server {server_id}: {exc}") from exc
        except (hcloud.HCloudException, OSError) as exc:
            raise ProviderError(f"read server {server_id}: {exc}") from exc
        with _calling(f"read server {server_id}'s create action"):
            return self._server(server)

    def _server(self, server: BoundServer) -> CloudServer:
        """A server in the fleet's terms, its create Action read when its
        status leaves the server's row to it: a server in the booting, off,
        or unknown row (phases.FAILED_CREATE_ROWS). A running, deleting, or
        gone one keeps its row whatever the Action says, so it costs no
        call. An unavailable auxiliary history leaves only this resource
        unknown, with its identity and the precise diagnostic retained."""
        if _row(server) not in FAILED_CREATE_ROWS or server.status in _TRANSIENT_UNKNOWN:
            return _cloud_server(server)
        try:
            if self._cooldown is not None:
                self._cooldown.check()
            failed = self._create_failed(server)
        except (hcloud.HCloudException, OSError, ProviderRateLimited) as exc:
            detail = str(exc)
            if (
                isinstance(exc, ProviderRateLimited)
                or isinstance(exc, hcloud.APIException)
                and exc.code == "rate_limit_exceeded"
            ):
                detail = "rate_limit_exceeded; " + str(ProviderRateLimited())
                if self._cooldown is not None:
                    self._cooldown.limited()
            return replace(
                _cloud_server(server),
                reported=Reported.UNKNOWN,
                self_off=False,
                provider_read_error=f"create action history for server {server.id} could not be read: {detail}",
            )
        return _cloud_server(server, failed)

    def _create_failed(self, server: BoundServer) -> bool:
        """Whether Hetzner ended the server's create in error: its
        create_server Action (_CREATE_SERVER) is among its errored actions.
        Read from the provider, through the server's own actions, at every
        reading: never from a label or a journal line.

        `ServersClient.get_actions(server, status=None, sort=None) ->
        list[BoundAction]` reads every page of `get_actions_list`, which
        sends GET /servers/{server.id}/actions with `params["status"] =
        status` (servers/client.py:714-757, actions/client.py:96-122,
        core/client.py:35-58), so only errored actions come back, however
        many. `Action.command` and `Action.status` are the API's own fields
        (actions/domain.py:28-79). Raises what the SDK raises: a guess
        would be the bug itself."""
        actions = self._client.servers.get_actions(server, status=[_ACTION_ERROR])
        return any(action.command == _CREATE_SERVER and action.status == _ACTION_ERROR for action in actions)

    @_operation(changes=True)
    def create_server(self, request: ServerRequest) -> CloudServer:
        return self._create(request)

    @_operation(changes=True)
    def create_builder(self, request: ServerRequest) -> CloudServer:
        # A Hetzner server that powers itself off stays, off and billed,
        # until it is deleted (hcloud servers/domain.py STATUS_OFF), so the
        # bake's builder is asked for as any server is (cassini-9rx5.39).
        return self._create(request)

    def _create(self, request: ServerRequest) -> CloudServer:
        if not (request.server_types and request.locations):
            # OutOfCapacity claims every pair was refused; with no pair to
            # try, nothing was.
            raise ProviderError(f"create server {request.name!r}: the request names no server type or no location")
        image = self._image(request.image)
        firewalls = [self._firewall(name) for name in request.firewalls]
        # The API takes an SSH key by id or name (`ssh_key.id_or_name`,
        # servers/client.py:674), so a name needs no lookup.
        ssh_keys = [SSHKey(id=int(key)) if key.isdigit() else SSHKey(name=key) for key in request.ssh_keys]
        refused: list[str] = []
        for server_type in request.server_types:
            for location in request.locations:
                pair = f"{server_type}/{location}"
                what = f"create server {request.name!r} as {pair}"
                try:
                    # `ServersClient.create(name, server_type, image,
                    # ssh_keys=None, volumes=None, firewalls=None,
                    # networks=None, user_data=None, labels=None,
                    # location=None, start_after_create=True, automount=None,
                    # placement_group=None, public_net=None) ->
                    # CreateServerResponse` (servers/client.py:618-712).
                    # `user_data` goes into the body as given when not None
                    # (:681-682), capped at 32 KiB by the API (:649-650).
                    # `public_net` becomes `{"enable_ipv4":
                    # public_net.enable_ipv4, "enable_ipv6":
                    # public_net.enable_ipv6}` (:690-699), from
                    # `ServerCreatePublicNetwork(ipv4=None, ipv6=None,
                    # enable_ipv4=True, enable_ipv6=True)`
                    # (servers/domain.py:454-476). Left out, the API gives the
                    # server both, and an IPv6 primary IP the fleet did not
                    # ask for (cassini-9rx5.11). The response's action is not
                    # awaited, nor read: a call's own answer confirms nothing
                    # (docs/architecture/fleet-state.md, step 8). Each later
                    # look reads the create Action back through the server's
                    # own actions (_create_failed, cassini-2i57.37), and
                    # until a look lists it the new server is booting.
                    response = self._client.servers.create(
                        name=request.name,
                        server_type=ServerType(name=server_type),
                        image=image,
                        ssh_keys=ssh_keys or None,
                        firewalls=firewalls or None,
                        user_data=request.user_data,
                        labels=dict(request.labels),
                        location=Location(name=location),
                        public_net=ServerCreatePublicNetwork(enable_ipv4=True, enable_ipv6=request.ipv6),
                    )
                except hcloud.APIException as exc:
                    if exc.code in _STOCK_CODES:
                        refused.append(f"{pair}: {exc}")
                        continue
                    if exc.code == _NAME_TAKEN:
                        raise ProviderError(
                            f"{what}: {exc}; a server named {request.name!r} already exists, "
                            "possibly this one from a retried request, so list the servers before trying again"
                        ) from exc
                    # Not about stock: a bad image, a project quota, a revoked
                    # token. Every other pair would fail the same way, and
                    # calling it OutOfCapacity would hide a configuration error.
                    raise ProviderError(f"{what}: {exc}") from exc
                except (hcloud.HCloudException, OSError) as exc:
                    raise ProviderError(f"{what}: {exc}; the server may exist, list the servers to see") from exc
                with _calling(f"read the server created as {pair}"):
                    return _cloud_server(response.server)
        raise OutOfCapacity(f"no stock for server {request.name!r}: " + "; ".join(refused))

    @_operation(changes=True)
    def set_labels(self, server_id: str, labels: Mapping[str, str]) -> CloudServer:
        # `ServersClient.update(server, name=None, labels=None) -> BoundServer`
        # sends PUT /servers/{id} with {"labels": ...}, which replaces the
        # label map (servers/client.py:759-784). The server it returns is
        # read as a listing reads it, its create Action included.
        sid = _server_id(server_id)
        with _calling(f"set labels on server {server_id}"):
            return self._server(self._client.servers.update(Server(id=sid), labels=dict(labels)))

    @_operation(changes=True)
    def delete_server(self, condemned: Condemned) -> Termination | None:
        # `ServersClient.delete(server) -> BoundAction` sends DELETE
        # /servers/{server.id} (servers/client.py:826-835). The SDK does not
        # make it idempotent: a server already gone is APIException code
        # "not_found". That is the end state the caller asked for, so it is
        # success, as in fleeting-plugin-hetzner's cleanup
        # (handler_server.go:63-67): Hetzner's reads do not lag its writes,
        # and `GET /servers/{id}` answering not_found is the page's witness
        # of `gone`. For a builder, use the action's finish time when available.
        # Only what the delete gate condemned is
        # deleted (cassini-2i57.9); a plain id is a TypeError.
        server_id = condemned_id(condemned)
        sid = _server_id(server_id)
        try:
            action = self._client.servers.delete(Server(id=sid))
        except hcloud.APIException as exc:
            if exc.code == _NOT_FOUND:
                return None
            raise ProviderError(f"delete server {server_id}: {exc}") from exc
        except (hcloud.HCloudException, OSError) as exc:
            raise ProviderError(f"delete server {server_id}: {exc}") from exc

        return self._builder_termination(condemned, action, sid) if condemned.builder else None

    def _builder_termination(self, condemned: Condemned, action: BoundAction, sid: int) -> Termination | None:
        action_id = action.id
        # The scoped action stays readable after the server leaves its list.
        for delay in (1.0, 2.0, 4.0, 5.0):
            if action.status != "running":
                break
            time.sleep(delay)
            try:
                action = self._client.servers.actions.get_by_id(action_id)
            except (hcloud.HCloudException, OSError):
                return None
            if action.id != action_id:
                return None
        if action.command != "delete_server" or {("server", sid)} != {
            (resource["type"], resource["id"]) for resource in action.resources or ()
        }:
            return None
        if action.status == "error":
            raise ProviderError(f"delete server {sid}: action {action_id} failed: {action.error}")
        finished = action.finished
        if (
            action.status == "success"
            and finished is not None
            and finished.tzinfo is not None
            and condemned.created_at < finished <= self._termination_clock()
        ):
            return Termination(finished, "provider-delete-action")
        return None

    @_operation()
    def snapshot_server(self, server_id: str, description: str, labels: Mapping[str, str]) -> CloudImage:
        # `ServersClient.create_image(server, description=None, type=None,
        # labels=None) -> CreateImageResponse` sends POST
        # /servers/{id}/actions/create_image with the three fields it is
        # given (servers/client.py:980-1015); the response's `image` is
        # bound at once (`CreateImageResponse(action, image)`,
        # images/domain.py:150-168), `creating` until Hetzner has written it.
        # The action is not awaited here: the caller polls list_images for
        # `ready`, so no single call blocks for the minutes a disk copy takes.
        sid = _server_id(server_id)
        with _calling(f"snapshot server {server_id}"):
            response = self._client.servers.create_image(
                Server(id=sid), description=description, type=_SNAPSHOT, labels=dict(labels)
            )
            return _cloud_image(response.image)

    @_operation()
    def list_images(self, label_selector: str) -> list[CloudImage]:
        # `ImagesClient.get_all(name=None, label_selector=None, bound_to=None,
        # type=None, architecture=None, sort=None, status=None,
        # include_deprecated=None) -> list[BoundImage]` (images/client.py:
        # 270-280) reads every page. Its `status` filter is not used: get_list
        # sends `params["status"] = per_page` (images/client.py:261-262), so
        # readiness is read from each image instead. An image not yet
        # available costs one more call, to tell a failed one apart.
        with _calling(f"list images ({label_selector})"):
            images = self._client.images.get_all(label_selector=label_selector, type=[_SNAPSHOT])
            return [_cloud_image(image, image.status != _IMAGE_AVAILABLE and self._failed(image)) for image in images]

    def _failed(self, image: BoundImage) -> bool:
        """Whether Hetzner gave up writing the image: an action on it ended
        in error. Its create_image is the only action the fleet runs on a
        snapshot still being written.

        `ImagesClient.get_actions_list(image, status=None, sort=None,
        page=None, per_page=None) -> ActionsPageResult` sends GET
        /images/{image.id}/actions with `params["status"] = status`
        (images/client.py:153-176, actions/client.py:96-122), so only
        errored actions come back, and any one of them is enough: the first
        page answers. Raises what the SDK raises; the caller's _calling
        makes it a ProviderError, since a guess would be the bug itself.
        """
        page = self._client.images.get_actions_list(image, status=[_ACTION_ERROR])
        return any(action.status == _ACTION_ERROR for action in page.actions)

    @_operation()
    def delete_image(self, image_id: str) -> None:
        # `ImagesClient.delete(image) -> bool` sends DELETE /images/{id}
        # and returns True; an error is an APIException (images/client.py:
        # 386-394). An image already gone ("not_found") is the end state the
        # caller asked for, as in delete_server.
        if not image_id.isdigit():
            raise ProviderError(f"{image_id!r} is not a Hetzner image id")
        try:
            self._client.images.delete(Image(id=int(image_id)))
        except hcloud.APIException as exc:
            if exc.code == _NOT_FOUND:
                return
            raise ProviderError(f"delete image {image_id}: {exc}") from exc
        except (hcloud.HCloudException, OSError) as exc:
            raise ProviderError(f"delete image {image_id}: {exc}") from exc

    def _image(self, image: str) -> Image:
        """The pool's `image`: an id, a snapshot's description, or a system
        image name, in that order.

        A snapshot has no name, only a description, so a name lookup cannot
        find it. `ImagesClient.get_all(name=None, label_selector=None,
        bound_to=None, type=None, ...)` (images/client.py:270-280) lists the
        snapshots; the newest available one with the description wins, so
        re-baking the image under the same description takes effect as soon
        as Hetzner has written it, and a snapshot still `creating`, which no
        server can boot from yet, is passed over. Anything else goes to the
        API as a name, which it resolves for system images
        (`image.id_or_name`, servers/client.py:668).
        """
        if image.isdigit():
            return Image(id=int(image))
        with _calling(f"list snapshots to find image {image!r}"):
            matching = [
                i
                for i in self._client.images.get_all(type=[_SNAPSHOT])
                if i.description == image and i.status == _IMAGE_AVAILABLE
            ]
        # The one ordering rule every adapter applies to a provider's
        # images (ports.newest, over policy.newest_key, cassini-2i57.16),
        # on the snapshots as Hetzner listed them: a snapshot with no
        # creation time is refused here as a listing refuses one
        # (list_images), rather than ordered as the oldest.
        picked = ports.newest([_cloud_image(i) for i in matching])
        if picked is not None:
            return Image(id=int(picked.id))
        return Image(name=image)

    def _firewall(self, firewall: str) -> Firewall:
        """A firewall by id, or by name looked up to its id: the create call
        sends `[{"firewall": firewall.id}]` and nothing else
        (servers/client.py:680). `FirewallsClient.get_by_name(name) ->
        BoundFirewall | None` (firewalls/client.py:343-350)."""
        if firewall.isdigit():
            return Firewall(id=int(firewall))
        with _calling(f"look up firewall {firewall!r}"):
            found = self._client.firewalls.get_by_name(firewall)
        if found is None or found.id is None:
            raise ProviderError(f"no firewall named {firewall!r} in this Hetzner project; no server was created")
        return Firewall(id=found.id)


def from_environment(
    environ: Mapping[str, str] | None = None,
    *,
    cooldown: ProviderCooldown | None = None,
    changed: Callable[[], AbstractContextManager[None]] | None = None,
) -> HetznerProvider:
    """The adapter fleet/context.py builds for a Hetzner pool,
    configured from the environment: the token from HCLOUD_TOKEN (or what
    the pool's token_file names, which the context passes in its place), and
    HCLOUD_ENDPOINT if set.

    `hcloud.Client(token, api_endpoint="https://api.hetzner.cloud/v1",
    application_name=None, application_version=None, poll_interval=1.0,
    poll_max_retries=120, timeout=None, ...)` (_client.py:140-151).
    """
    env = os.environ if environ is None else environ
    token = (env.get(TOKEN_ENV) or "").strip()
    if not token:
        raise ProviderError(
            f"{TOKEN_ENV} is not set: the Hetzner Cloud adapter needs an API token for the fleet project"
        )
    endpoint = (env.get(ENDPOINT_ENV) or "").strip()
    if endpoint:
        client = hcloud.Client(token, api_endpoint=endpoint, application_name="cassini", timeout=_TIMEOUT_S)
    else:
        client = hcloud.Client(token, application_name="cassini", timeout=_TIMEOUT_S)
    return HetznerProvider(client, cooldown=cooldown, changed=changed)
