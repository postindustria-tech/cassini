"""Applying controller looks persist billing facts; reports never price.

This service uses only the journal/provider ports. It cannot grant a delete,
change labels, or open a workload connection of its own.
"""

from __future__ import annotations

import time as clock
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from typing import cast

from cassini.fleet import domain, gate, transitions
from cassini.fleet.billing import (
    Charge,
    Resource,
    Usage,
    builder_end_from_read,
    merge_dimensions,
    merge_resource,
    validate_charges,
)
from cassini.fleet.context import FleetContext
from cassini.fleet.inventory import FleetStatus
from cassini.fleet.ports import CloudImage, Gone, Pricer


def remember_builder(ctx: FleetContext, pool: domain.Pool, server: domain.CloudServer) -> None:
    creator = ctx.creator("cassini fleet bake")
    resource = _builder_resource(pool, server, creator.identifier if creator is not None else None)
    ctx.journal.append([transitions.billing_resource_line(resource)])


def _builder_resource(pool: domain.Pool, server: domain.CloudServer, creator: str | None) -> Resource:
    return Resource(
        pool.provider.value,
        pool.name,
        server.id,
        server.name,
        server.created_at,
        None,
        server.server_type,
        server.location,
        "builder",
        server.billing_dimensions,
        creator,
    )


def remember_builder_deletion(
    ctx: FleetContext, pool: domain.Pool, deletion: gate.Deleted, *, original: domain.CloudServer | None = None
) -> None:
    """Record the gate's exact generation, along with any terminal receipt."""
    server = deletion.server
    creator = ctx.creator("cassini fleet bake")
    resource = _builder_resource(
        pool, server, server.labels.get(domain.CREATOR_LABEL) or (creator.identifier if creator else None)
    )
    dimensions = dict(resource.dimensions)
    if pool.provider is domain.Provider.AWS and dimensions.get("created-at-basis") == "provider-launch-time":
        if original is not None and original.billing_dimensions.get("created-at-basis") == "observed-create-response":
            dimensions = merge_dimensions(original.billing_dimensions, dimensions)
            if original.created_at != server.created_at:
                dimensions["supersedes-created-at"] = original.created_at.isoformat()
        elif original is None:
            # With a stale builder the bake may have died before it saw
            # LaunchTime. Only one provisional receipt for this EC2 identity
            # can be linked, using the original pool, ID, name and region.
            history = transitions.billing_history(ctx.journal.history())
            region = dimensions.get("region")
            matches = [
                candidate.started_at
                for candidate in history.resources
                if (candidate.provider, candidate.pool, candidate.kind, candidate.server_id, candidate.name)
                == (resource.provider, resource.pool, resource.kind, resource.server_id, resource.name)
                and region
                and candidate.dimensions.get("region") == region
                and candidate.dimensions.get("created-at-basis") == "observed-create-response"
            ]
            if len(matches) == 1:
                dimensions["supersedes-created-at"] = matches[0].isoformat()
    termination = deletion.termination
    if termination is not None:
        dimensions = merge_dimensions(dimensions, termination.dimensions)
        resource = replace(resource, ended_at=termination.ended_at, end_basis=termination.basis)
    resource = replace(resource, dimensions=dimensions)
    ctx.journal.append([transitions.billing_resource_line(resource)])


def settle(
    ctx: FleetContext, fleet: FleetStatus, images: tuple[tuple[domain.Pool, CloudImage], ...] = ()
) -> tuple[str, ...]:
    """Retry unpriced closed resources, deduplicating successful charge keys.

    The caller owns the applying reconcile lock. Freeze the first gone
    observation before calling a pricing API, so retries use the same end.
    Journal failures and price failures are reported independently of the
    already-existing deletion decisions.
    """
    errors: list[str] = []
    try:
        history = transitions.billing_history(ctx.journal.history())
    except (OSError, AttributeError) as exc:
        return (f"billing history unavailable: {exc}",)
    resources = {resource.key: resource for resource in history.resources}
    recorded_uses = {(u.resource_key, u.wid, u.run_id): u for u in history.usages}
    additions = []
    seen_images: set[str] = set()
    for image_pool, image in images:
        resource = Resource(
            image_pool.provider.value,
            image_pool.name,
            image.id,
            image.description or image.id,
            image.created_at,
            None,
            "",
            "",
            "image",
            {"size-gb": image.billing_size_gb} if image.billing_size_gb is not None else {},
            image.labels.get(domain.CREATOR_LABEL),
        )
        if resource.key not in resources:
            resources[resource.key] = resource
            additions.append(transitions.billing_resource_line(resource))
        seen_images.add(resource.key)
    blocked_resources: set[str] = set()
    observed = [(view.machine, view) for view in fleet.machines] + [(machine, None) for machine in fleet.gone]
    for machine, view in observed:
        server = machine.server
        if server is None:
            key = "permanent:" + machine.name
        else:
            machine_pool = fleet.pool_named(machine.pool)
            if machine_pool is None:
                continue
            matching = [
                r
                for r in resources.values()
                if r.provider == machine_pool.provider.value
                and r.pool == machine.pool
                and r.server_id == server.id
                and r.started_at == server.created_at
                and r.kind != "image"
            ]
            try:
                current = Resource(
                    machine_pool.provider.value,
                    machine_pool.name,
                    server.id,
                    server.name,
                    server.created_at,
                    fleet.observed_at if server.gone else None,
                    server.server_type,
                    server.location,
                    matching[0].kind if len(matching) == 1 else server.labels.get(domain.FLEET_LABEL, "server"),
                    server.billing_dimensions,
                    server.labels.get(domain.CREATOR_LABEL),
                )
            except ValueError as exc:
                errors.append(f"billing metadata refused for {machine.name}: {exc}")
                continue
            if not matching:
                resources[current.key] = current
                additions.append(transitions.billing_resource_line(current))
                key = current.key
            elif len(matching) == 1:
                previous = matching[0]
                key = previous.key
                try:
                    current = merge_resource(previous, current)
                except ValueError as exc:
                    errors.append(f"billing metadata refused for {machine.name}: {exc}")
                    additions.append(transitions.billing_attempt_failure_line(previous, str(exc)))
                    blocked_resources.add(key)
                    continue
                if current != previous:
                    resources[key] = current
                    additions.append(transitions.billing_resource_line(current))
            else:
                errors.append(f"ambiguous billing generation for {machine.name}/{server.id}; usage not guessed")
                continue
        # Cloud API metadata is authoritative independently of Docker/SSH
        # health. Only actual run usage requires the complete workload poll.
        if view is None or not view.observation.complete:
            continue
        for run in view.observation.runs:
            if not run.run_id or run.started_at is None:
                if (key, run.id, run.run_id or "unknown") not in history.incomplete_usages:
                    additions.append(transitions.billing_incomplete_usage(key, machine.name, run.id, run.run_id))
                continue
            try:
                usage = Usage(
                    key,
                    machine.name,
                    run.id,
                    run.run_id,
                    run.started_at,
                    run.finished_at,
                    run.project,
                    run.initiator,
                    run.canonical_identity,
                )
            except ValueError as exc:
                errors.append(f"invalid billing usage {run.run_id} on {machine.name}: {exc}")
                if (key, run.id, run.run_id) not in history.incomplete_usages:
                    additions.append(
                        transitions.billing_incomplete_usage(
                            key, machine.name, run.id, run.run_id, reason="invalid daemon interval"
                        )
                    )
                continue
            prior_use = recorded_uses.get((key, run.id, run.run_id))
            if prior_use != usage:
                additions.append(transitions.billing_usage_line(usage))
    try:
        if additions:
            ctx.journal.append(additions)
    except OSError as exc:
        return (*errors, f"billing evidence could not be journalled: {exc}")
    resource_charges: dict[str, list[Charge]] = {}
    for charge in history.charges:
        resource_charges.setdefault(charge.resource_key, []).append(charge)
    eligible = []
    daily_limit = datetime.combine(fleet.observed_at.date(), time(), timezone.utc)
    for resource in sorted(resources.values(), key=lambda item: item.key):
        if resource.key in blocked_resources:
            continue
        prior = resource_charges.get(resource.key, [])
        if resource.kind == "image":
            through = max(
                (c.ended_at for c in prior if c.component == "image-storage" and c.ended_at is not None),
                default=resource.started_at,
            )
            if resource.key in seen_images and through < daily_limit:
                eligible.append(resource)
        elif resource.kind == "builder" and resource.ended_at is None:
            eligible.append(resource)
        elif (
            resource.ended_at is not None
            and resource.ended_at > resource.started_at
            and not (
                resource.key in history.complete_sets and prior and all(charge.amount is not None for charge in prior)
            )
        ):
            eligible.append(resource)
    if history.settlement_cursor:
        eligible = [r for r in eligible if r.key > history.settlement_cursor] + [
            r for r in eligible if r.key <= history.settlement_cursor
        ]
    # Two resources and ten wall seconds include SDK startup/backoff. A
    # durable cursor advances even on failure, so an unavailable old pool
    # cannot monopolize every next reconcile. No API in any report.
    deadline = clock.monotonic() + 10
    for resource in eligible[:2]:
        remaining = deadline - clock.monotonic()
        if remaining <= 0.05:
            break
        prior = resource_charges.get(resource.key, [])
        try:
            if history.settlement_cursor != resource.key:
                ctx.journal.append([transitions.billing_cursor_line(resource.key)])
        except OSError as exc:
            errors.append(f"billing cursor could not be journalled: {exc}")
            break
        if resource.kind == "image":
            # At most seven daily records per selected image per batch.
            # Physical/incremental storage coverage is never invented.
            known_end = max(
                (c.ended_at for c in prior if c.component == "image-storage" and c.ended_at is not None),
                default=resource.started_at,
            )
            start = known_end
            limit = datetime.combine(fleet.observed_at.date(), time(), timezone.utc)
            for _ in range(7):
                if start >= limit:
                    break
                end = min(datetime.combine(start.date() + timedelta(days=1), time(), timezone.utc), limit)
                pending = Charge(
                    resource.key,
                    "image-storage",
                    start,
                    end,
                    None,
                    None,
                    "daily-GB-month-unpriced",
                    (),
                    "physical/incremental billable-size and historical storage proration/rate evidence required",
                )
                try:
                    ctx.journal.append([transitions.billing_charge_line(pending)])
                except OSError as exc:
                    errors.append(f"image storage evidence could not be journalled: {exc}")
                    break
                start = end
            continue
        pool = next(
            (p for p in ctx.config.pools if p.name == resource.pool and p.provider.value == resource.provider), None
        )
        try:
            if pool is None:
                raise ValueError("original provider pool is no longer configured")
            local = getattr(ctx, "pricer", None)
            if resource.ended_at is None or not resource.server_type or not resource.location:
                if local is not None:
                    resource = local.witness(
                        resource, fleet.observed_at, timeout_s=max(0.01, deadline - clock.monotonic())
                    )
                    if resource is None:
                        continue
                    if resource.ended_at is None:
                        if resource != next((r for r in history.resources if r.key == resource.key), None):
                            ctx.journal.append([transitions.billing_resource_line(resource)])
                        continue
                else:
                    read = ctx.providers(pool).read_server(resource.server_id, resource.started_at)
                    if isinstance(read, Gone):
                        resource = merge_resource(resource, replace(resource, ended_at=fleet.observed_at))
                    else:
                        dimensions = dict(read.billing_dimensions)
                        terminal = builder_end_from_read(resource, dimensions, fleet.observed_at) if read.gone else None
                        ended_at = terminal if terminal is not None else fleet.observed_at
                        resource = merge_resource(
                            resource,
                            Resource(
                                resource.provider,
                                resource.pool,
                                read.id,
                                read.name,
                                read.created_at,
                                ended_at if read.gone else None,
                                read.server_type,
                                read.location,
                                resource.kind,
                                dimensions,
                                read.labels.get(domain.CREATOR_LABEL),
                                "provider-termination" if terminal else "observed-gone",
                            ),
                        )
                    if resource.ended_at is None:
                        if resource != next((r for r in history.resources if r.key == resource.key), None):
                            ctx.journal.append([transitions.billing_resource_line(resource)])
                        continue
            # This exact closed period is durable BEFORE the API request.
            if resource.key not in history.recorded_resources or resource != next(
                (r for r in history.resources if r.key == resource.key), None
            ):
                ctx.journal.append([transitions.billing_resource_line(resource)])
            charges = (
                local.price_server(resource, timeout_s=max(0.01, deadline - clock.monotonic()))
                if local is not None
                else cast(Pricer, ctx.providers(pool)).price_server(resource)
            )
            validate_charges(resource, charges)
            if not {c.component for c in prior}.issubset({c.component for c in charges}):
                raise ValueError("pricing response lost a previously known component")
        except Exception as exc:  # noqa: BLE001 -- preserve unpriced fact for retry; no mutation authority
            errors.append(f"unpriced {resource.name}: {exc}")
            try:
                ctx.journal.append([transitions.billing_attempt_failure_line(resource, str(exc))])
            except OSError as journal_exc:
                errors.append(f"pricing attempt diagnostic could not be journalled: {journal_exc}")
            # A whole-request failure is no new price evidence. Preserve
            # every prior amount AND unknown component for the next retry.
            if prior:
                continue
            if resource.ended_at is None:
                continue
            charges = (
                Charge(
                    resource.key,
                    "compute",
                    resource.started_at,
                    resource.ended_at,
                    None,
                    None,
                    "unpriced",
                    (),
                    str(exc),
                ),
            )
        frozen_success = {charge.key: charge for charge in history.charges if charge.amount is not None}
        charges = tuple(frozen_success.get(charge.key, charge) for charge in charges)
        for charge in charges:
            if charge.amount is None:
                errors.append(f"unpriced {resource.name}/{charge.component}: {charge.error}")
        if resource.key not in history.complete_sets or tuple(prior) != charges:
            try:
                ctx.journal.append_billing_set(transitions.billing_charge_set_line(resource, charges))
            except (OSError, ValueError) as exc:
                errors.append(f"complete charge set for {resource.name} could not be journalled: {exc}")
    return tuple(dict.fromkeys(errors))
