"""Private fixed read-only SDK operation. Its parent owns the time budget."""

import json
import sys
from pathlib import Path
from typing import cast

from cassini.fleet import context
from cassini.fleet.billing import MAX_ENVELOPE_BYTES
from cassini.fleet.ports import Gone, Pricer
from cassini.fleet.pricing_transport import charge_data, resource_from


def _respond(payload: dict) -> None:
    encoded = json.dumps(payload)
    if len(encoded.encode("utf-8")) > MAX_ENVELOPE_BYTES:
        raise ValueError("pricing response exceeds4MiB bound")
    print(encoded)


def main() -> None:
    request = json.load(sys.stdin)
    if (
        not isinstance(request, dict)
        or set(request) != {"version", "operation", "config_path", "resource"}
        or request["version"] != 1
        or request["operation"] not in {"price-server", "read-server"}
    ):
        raise ValueError("unsupported fixed pricing operation")
    resource = resource_from(request["resource"])
    if resource.kind == "image":
        raise ValueError("pricing worker requires a server resource")
    ctx = context.build(Path(request["config_path"]), provider_only=True)
    pool = next(
        (p for p in ctx.config.pools if p.name == resource.pool and p.provider.value == resource.provider), None
    )
    if pool is None:
        raise ValueError("original provider pool is no longer configured")
    provider = ctx.providers(pool)
    if request["operation"] == "read-server":
        read = provider.read_server(resource.server_id, resource.started_at)
        facts = (
            None
            if isinstance(read, Gone)
            else {
                "server_id": read.id,
                "name": read.name,
                "created_at": read.created_at.isoformat(),
                "server_type": read.server_type,
                "location": read.location,
                "dimensions": dict(read.billing_dimensions),
            }
        )
        _respond({"version": 1, "gone": isinstance(read, Gone) or read.gone, "facts": facts})
        return
    if resource.ended_at is None:
        raise ValueError("pricing worker requires a closed server period")
    charges = cast(Pricer, provider).price_server(resource)
    _respond({"version": 1, "charges": [charge_data(charge) for charge in charges]})


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
