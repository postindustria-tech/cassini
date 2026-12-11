"""Bounded fixed requests to a fleet controller or worker.

Readers send bundled source and JSON data through the existing SSH transport;
the controller need not have this client's cassini version installed for reads.
Ingestion invokes its deployed Cassini with exact worker identity data.
No endpoint is inferred from the workload host or hardcoded here.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
from typing import Literal

from cassini import runtime

HOST_ENV = "CASSINI_FLEET_CONTROLLER"
DEFAULT_TIMEOUT_S = 60.0
MAX_TIMEOUT_S = 300.0
_USER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


class ControllerError(ValueError):
    """The controller could not be read; it is never evidence of no run."""


def validate_target(target: str) -> str:
    """Accept one SSH host or user@host; options and shell syntax are invalid."""
    if not isinstance(target, str) or not target or len(target) > 320:
        raise ControllerError("controller_host must be one SSH host or user@host")
    user, separator, host = target.rpartition("@")
    if separator:
        if not _USER.fullmatch(user):
            raise ControllerError("controller_host must be one SSH host or user@host")
    else:
        host = target
    if not _HOST.fullmatch(host):
        try:
            ipaddress.ip_address(host.removeprefix("[").removesuffix("]"))
        except ValueError:
            raise ControllerError("controller_host must be one SSH host or user@host") from None
    return target


def configured_host(controller_host: str | None = None) -> str | None:
    """The explicit environment override, else the file's endpoint, else none."""
    given = os.environ.get(HOST_ENV, controller_host)
    return validate_target(given) if given is not None else None


def read_journal(host: str, query: dict, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> runtime.CompletedProcess[str]:
    """Fetch journal evidence with the bundled reader and JSON request data."""
    return _request(host, query, operation="journal", timeout_s=timeout_s)


def read_archive(host: str, request: dict, *, timeout_s: float = MAX_TIMEOUT_S) -> runtime.CompletedProcess[str]:
    """Fetch an archive snapshot with the bundled reader and JSON request data."""
    return _request(host, request, operation="archive", timeout_s=timeout_s)


def read_costs(host: str, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> runtime.CompletedProcess[str]:
    """Read authoritative billing evidence, never credentials or provider state."""
    return _request(host, {"operation": "costs-history", "version": 1}, operation="costs", timeout_s=timeout_s)


def history(host: str) -> tuple[tuple[dict, ...], int]:
    """Validated authoritative history for accounting and deletion diagnostics."""
    response = read_costs(host)
    if response.returncode:
        raise ControllerError(f"controller history reader exited {response.returncode}: {response.stderr.strip()}")
    payload = json.loads(response.stdout)
    if (
        not isinstance(payload, dict)
        or payload.get("version") != 1
        or not isinstance(payload.get("lines"), list)
        or not all(isinstance(row, dict) for row in payload["lines"])
        or type(payload.get("skipped")) is not int
        or payload["skipped"] < 0
    ):
        raise ControllerError("controller history reader returned invalid evidence")
    return tuple(payload["lines"]), payload["skipped"]


def read_completed_inventory(
    host: str, request: dict, *, timeout_s: float = MAX_TIMEOUT_S
) -> runtime.CompletedProcess[str]:
    """Inventory or stage worker results through the fixed bundled program."""
    return _request(host, request, operation="inventory", timeout_s=timeout_s)


def ingest(
    host: str, *, machine: str, server_id: str, final: bool, timeout_s: float = MAX_TIMEOUT_S
) -> runtime.CompletedProcess[str]:
    """Ask deployed Cassini to acknowledge ingestion of this exact worker."""
    request = {"machine": machine, "server_id": server_id, "final": final}
    return _request(host, request, operation="ingest", timeout_s=timeout_s)


def _request(
    host: str,
    request: dict,
    *,
    operation: Literal["journal", "archive", "inventory", "ingest", "costs"],
    timeout_s: float,
) -> runtime.CompletedProcess[str]:
    target = validate_target(host)
    if not math.isfinite(timeout_s) or not 0 < timeout_s <= MAX_TIMEOUT_S:
        raise ControllerError(f"controller timeout must be greater than zero and at most {MAX_TIMEOUT_S:g}s")
    try:
        if operation == "archive":
            done = runtime.read_controller_archive(target, request, timeout=timeout_s)
        elif operation == "costs":
            done = runtime.read_controller_costs(target, request, timeout=timeout_s)
        elif operation == "journal":
            done = runtime.read_controller_journal(target, request, timeout=timeout_s)
        elif operation == "inventory":
            done = runtime.read_completed_inventory(target, request, timeout=timeout_s)
        else:
            done = runtime.ingest_controller(
                target,
                machine=request["machine"],
                server_id=request["server_id"],
                final=request["final"],
                timeout=timeout_s,
            )
    except runtime.TimeoutExpired:
        raise ControllerError(f"controller {target} did not answer within {timeout_s:g}s") from None
    except OSError as exc:
        raise ControllerError(f"controller {target} could not be reached: {exc}") from None
    if done.returncode == 255:
        detail = done.stderr.strip().splitlines()
        raise ControllerError(f"controller {target} SSH failed: {detail[-1] if detail else 'exit 255'}")
    return done
