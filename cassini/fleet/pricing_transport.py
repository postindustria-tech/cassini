"""Fixed local pricing-worker protocol: typed evidence, no command input."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from cassini import runtime
from cassini.fleet.billing import (
    MAX_CHARGES,
    MAX_ENVELOPE_BYTES,
    Charge,
    Resource,
    builder_end_from_read,
    merge_resource,
)


def resource_data(resource: Resource) -> dict:
    return {
        "provider": resource.provider,
        "pool": resource.pool,
        "server_id": resource.server_id,
        "name": resource.name,
        "started_at": resource.started_at.isoformat(),
        "ended_at": resource.ended_at.isoformat() if resource.ended_at else None,
        "server_type": resource.server_type,
        "location": resource.location,
        "kind": resource.kind,
        "dimensions": dict(resource.dimensions),
        "creator": resource.creator,
        "end_basis": resource.end_basis,
    }


def resource_from(data: dict) -> Resource:
    return Resource(
        **{
            **data,
            "started_at": datetime.fromisoformat(data["started_at"]),
            "ended_at": datetime.fromisoformat(data["ended_at"]) if data.get("ended_at") else None,
        }
    )


def charge_data(charge: Charge) -> dict:
    return {
        "resource_key": charge.resource_key,
        "component": charge.component,
        "started_at": charge.started_at.isoformat(),
        "ended_at": charge.ended_at.isoformat() if charge.ended_at else None,
        "amount": str(charge.amount) if charge.amount is not None else None,
        "currency": charge.currency,
        "rule": charge.rule,
        "rates": list(charge.rates),
        "error": charge.error,
        "provenance": charge.provenance,
        "quoted_at": charge.quoted_at.isoformat() if charge.quoted_at else None,
        "status": charge.status,
    }


def charges_from(data: list[dict]) -> tuple[Charge, ...]:
    if len(data) > MAX_CHARGES or any(
        item.get("amount") is not None and not isinstance(item["amount"], str) for item in data
    ):
        raise ValueError("pricing response must contain bounded exact decimal strings")
    return tuple(
        Charge(
            **{
                **item,
                "started_at": datetime.fromisoformat(item["started_at"]),
                "ended_at": datetime.fromisoformat(item["ended_at"]),
                "amount": Decimal(item["amount"]) if item["amount"] is not None else None,
                "rates": tuple(tuple(pair) for pair in item["rates"]),
                "quoted_at": datetime.fromisoformat(item["quoted_at"]) if item.get("quoted_at") else None,
            }
        )
        for item in data
    )


class LocalPricing:
    """A bounded child owns all SDK calls and SDK-internal retries."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def price_server(self, resource: Resource, *, timeout_s: float) -> tuple[Charge, ...]:
        request = {
            "version": 1,
            "operation": "price-server",
            "config_path": str(self.path),
            "resource": resource_data(resource),
        }
        done = runtime.price_fleet_resource(json.dumps(request), timeout_s=timeout_s)
        if done.returncode:
            raise ValueError(f"pricing worker exited {done.returncode}: {done.stderr.strip()[-1000:]}")
        if len(done.stdout.encode("utf-8")) > MAX_ENVELOPE_BYTES:
            raise ValueError("pricing response exceeds4MiB bound")
        payload = json.loads(done.stdout)
        if not isinstance(payload, dict) or payload.get("version") != 1 or not isinstance(payload.get("charges"), list):
            raise ValueError("invalid pricing-worker response")
        return charges_from(payload["charges"])

    def witness(self, resource: Resource, observed_at: datetime, *, timeout_s: float) -> Resource | None:
        request = {
            "version": 1,
            "operation": "read-server",
            "config_path": str(self.path),
            "resource": resource_data(resource),
        }
        done = runtime.price_fleet_resource(json.dumps(request), timeout_s=timeout_s)
        if done.returncode:
            raise ValueError(f"billing witness worker exited {done.returncode}: {done.stderr.strip()[-1000:]}")
        if len(done.stdout.encode("utf-8")) > MAX_ENVELOPE_BYTES:
            raise ValueError("billing witness response exceeds4MiB bound")
        payload = json.loads(done.stdout)
        if not isinstance(payload, dict) or payload.get("version") != 1 or type(payload.get("gone")) is not bool:
            raise ValueError("invalid billing witness response")
        facts = payload.get("facts")
        dimensions = dict(resource.dimensions)
        if facts is not None:
            if (
                not isinstance(facts, dict)
                or not all(
                    isinstance(facts.get(key), str)
                    for key in ("server_id", "name", "created_at", "server_type", "location")
                )
                or facts.get("server_id") != resource.server_id
                or facts.get("name") != resource.name
                or datetime.fromisoformat(facts["created_at"]) != resource.started_at
                or not isinstance(facts.get("dimensions"), dict)
                or not all(isinstance(k, str) and isinstance(v, str) for k, v in facts["dimensions"].items())
            ):
                raise ValueError("billing witness returned a different instance generation or invalid dimensions")
            dimensions = dict(facts["dimensions"])
            for name in ("compute-ended-at", "resource-ended-at"):
                if name in dimensions:
                    moment = datetime.fromisoformat(dimensions[name])
                    if moment.tzinfo is None or moment < resource.started_at or moment > observed_at:
                        raise ValueError("billing witness returned an invalid or future provider clock")
            if (
                dimensions.get("resource-ended-at")
                and dimensions.get("compute-ended-at")
                and datetime.fromisoformat(dimensions["compute-ended-at"])
                > datetime.fromisoformat(dimensions["resource-ended-at"])
            ):
                raise ValueError("resource termination precedes witnessed compute end")
        if facts is None and not payload["gone"]:
            raise ValueError("billing witness has neither server facts nor a terminal witness")
        terminal = (
            builder_end_from_read(resource, dimensions, observed_at) if payload["gone"] and facts is not None else None
        )
        ended_at = terminal if terminal is not None else observed_at
        return merge_resource(
            resource,
            replace(
                resource,
                ended_at=ended_at if payload["gone"] else None,
                end_basis="provider-termination" if terminal else "observed-gone",
                dimensions=dimensions,
                server_type=facts["server_type"] if facts else "",
                location=facts["location"] if facts else "",
            ),
        )
