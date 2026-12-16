"""Journal-only usage accounting and the fleet costs use case.

Concurrent runs share each interval equally. Idle time is its own category;
the creator of a warm machine never inherits another person's run usage.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, localcontext

from cassini import initiator
from cassini.fleet.billing import (
    OBSERVED_END_BASES,
    Charge,
    CostRow,
    Report,
    Resource,
    TimeRow,
    Usage,
    combined_time_status,
    known_seconds_sum,
    machine_time_shares,
    money,
    seconds,
    validate_charges,
)


def report(*, since: str | None = None, by: str = "run") -> Report:
    """Use the controller's journal exclusively when an endpoint is configured.

    Build only the provider-only context: this command needs no workload
    probes, SSH identities, provider listing or SSM credential material.
    """
    from cassini.fleet import context, controller, transitions

    if by not in {"run", "project", "day", "server"}:
        raise ValueError("--by must be run, project, day or server")
    start = None
    if since is not None:
        try:
            start = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            if start.date().isoformat() != since:
                raise ValueError
        except ValueError:
            raise ValueError("--since must be an ISO date YYYY-MM-DD (UTC)") from None
    ctx = context.build(provider_only=True)
    try:
        skipped = 0
        if ctx.remote_controller:
            records, skipped = controller.history(ctx.remote_controller)
        else:
            records = ctx.journal.history()
            skipped = getattr(ctx.journal, "skipped", 0)
        history = transitions.billing_history(records)
    except (OSError, ValueError, controller.ControllerError) as exc:
        return Report((), {}, (str(exc),), by)
    issues = history.issues + ((f"{skipped} malformed journal records; accounting incomplete",) if skipped else ())
    done = account(history.resources, history.usages, history.charges, since=start, by=by, issues=issues)
    return replace(done, backup_configured=bool(ctx.config.journal_backup_bucket and ctx.config.journal_backup_prefix))


def _days(start: datetime, end: datetime) -> Iterable[datetime]:
    day = datetime.combine(start.date() + timedelta(days=1), time(), timezone.utc)
    while day < end:
        yield day
        day += timedelta(days=1)


def _parts(resource: Resource, uses: tuple[Usage, ...], start: datetime, end: datetime):
    cuts = {start, end, *_days(start, end)}
    for use in uses:
        if use.ended_at is not None and use.started_at < end and use.ended_at > start:
            cuts.update((max(start, use.started_at), min(end, use.ended_at)))
    ordered = sorted(cuts)
    for left, right in zip(ordered, ordered[1:], strict=False):
        active = [u for u in uses if u.started_at <= left and u.ended_at is not None and u.ended_at >= right]
        selected: list[Usage | None] = list(active) if active else [None]
        for selected_use in selected:
            yield left, right, selected_use, seconds(left, right) / (len(active) or 1)


def _timing(resources: tuple[Resource, ...], usages: tuple[Usage, ...], since: datetime | None) -> tuple[TimeRow, ...]:
    """Project timing once from original usage clocks, never money rows."""
    by_resource: dict[str, list[Usage]] = {}
    for use in usages:
        by_resource.setdefault(use.resource_key, []).append(use)
    resource_map = {r.key: r for r in resources}
    grouped: dict[tuple, TimeRow] = {}

    def add(
        category: str,
        server: str,
        key: str,
        use: Usage | None,
        day: date,
        elapsed: Decimal | None,
        allocated: Decimal | None,
        status: str,
    ) -> None:
        row = TimeRow(
            category,
            server,
            key,
            use.run_id if use else None,
            use.project if use else None,
            use.initiator if use else resource_map[key].creator if key in resource_map else None,
            day.isoformat(),
            elapsed,
            allocated,
            status,
        )
        identity = (category, key, row.run_id, row.project, row.initiator, row.day)
        previous = grouped.get(identity)
        grouped[identity] = (
            row
            if previous is None
            else replace(
                previous,
                elapsed_seconds=known_seconds_sum(previous.elapsed_seconds, elapsed),
                allocated_machine_seconds=known_seconds_sum(previous.allocated_machine_seconds, allocated),
                time_status=combined_time_status(previous.time_status, status),
            )
        )

    for key in dict.fromkeys((*resource_map, *by_resource)):
        resource = resource_map.get(key)
        if resource is not None and resource.kind == "image":
            continue
        uses = by_resource.get(key, [])
        server = resource.name if resource is not None else uses[0].server
        start = min([u.started_at for u in uses] + ([resource.started_at] if resource is not None else []))
        start = max(start, since) if since else start
        ends = [u.ended_at for u in uses if u.ended_at is not None]
        if resource is not None and resource.ended_at is not None:
            ends.append(resource.ended_at)
        end = max(ends, default=start)
        cuts = {start, end, *_days(start, end)} if end > start else set()
        for use in uses:
            if start < use.started_at < end:
                cuts.add(use.started_at)
            if use.ended_at is not None and start < use.ended_at < end:
                cuts.add(use.ended_at)
        if resource is not None:
            for boundary in (resource.started_at, resource.ended_at):
                if boundary is not None and start < boundary < end:
                    cuts.add(boundary)
        ordered = sorted(cuts)
        open_seen: set[tuple[str, str]] = set()
        for left, right in zip(ordered, ordered[1:], strict=False):
            active = [u for u in uses if u.started_at <= left and (u.ended_at is None or u.ended_at >= right)]
            uncertain = any(u.ended_at is None for u in active)
            inside = resource is None or (
                left >= resource.started_at and (resource.ended_at is None or right <= resource.ended_at)
            )
            length = seconds(left, right)
            if active:
                shares = machine_time_shares(length, len(active)) if not uncertain and inside else None
                for index, use in enumerate(active):
                    if use.ended_at is None:
                        open_seen.add((use.wid, use.run_id))
                    elapsed = length if use.ended_at is not None else None
                    allocated = shares[index] if shares is not None else None
                    status = (
                        "incomplete"
                        if elapsed is None or allocated is None
                        else ("known" if use.time_basis == "daemon" else "observed")
                    )
                    add("run", server, key, use, left.date(), elapsed, allocated, status)
            elif resource is not None and inside:
                category = "bake" if resource.kind == "builder" else "idle"
                add(
                    category,
                    server,
                    key,
                    None,
                    left.date(),
                    length,
                    length,
                    "observed" if resource.end_basis in OBSERVED_END_BASES else "known",
                )
        for use in uses:
            if use.ended_at == use.started_at and use.started_at >= start:
                inside = resource is None or (
                    resource.started_at <= use.started_at
                    and (resource.ended_at is None or use.started_at <= resource.ended_at)
                )
                add(
                    "run",
                    server,
                    key,
                    use,
                    use.started_at.date(),
                    Decimal(0),
                    Decimal(0) if inside else None,
                    ("known" if use.time_basis == "daemon" else "observed") if inside else "incomplete",
                )
            if use.ended_at is None and (use.wid, use.run_id) not in open_seen:
                add("run", server, key, use, max(start, use.started_at).date(), None, None, "incomplete")
        if resource is not None and resource.ended_at is None:
            add(
                "bake" if resource.kind == "builder" else "unattributed",
                server,
                key,
                None,
                start.date(),
                None,
                None,
                "incomplete",
            )
    return tuple(grouped.values())


def account(
    resources: tuple[Resource, ...],
    usages: tuple[Usage, ...],
    charges: tuple[Charge, ...],
    *,
    since: datetime | None = None,
    by: str = "run",
    issues: tuple[str, ...] = (),
) -> Report:
    if by not in {"run", "project", "day", "server"}:
        raise ValueError("by must be run, project, day or server")
    if since is not None and since.tzinfo is None:
        raise ValueError("since must include a timezone")
    rows: list[CostRow] = []
    problems = list(issues)
    verified_usages = []
    for usage in usages:
        try:
            user = initiator.of(usage.canonical_identity)
        except ValueError:
            user = None
        if user is None or user.identifier != usage.initiator:
            problems.append(f"unattributed canonical identity for run {usage.run_id} on {usage.server}")
            usage = replace(usage, initiator=None)
        verified_usages.append(usage)
    usages = tuple(verified_usages)
    unique: dict[tuple, Charge] = {}
    conflicted = set()
    for charge in charges:
        prior = unique.setdefault(charge.key, charge)
        if prior != charge:
            conflicted.add(charge.key)
            problems.append(f"conflicting charge for {charge.resource_key}/{charge.component}")
    usage_by_resource: dict[str, list[Usage]] = {}
    charge_by_resource: dict[str, list[Charge]] = {}
    for usage in usages:
        usage_by_resource.setdefault(usage.resource_key, []).append(usage)
    for charge in unique.values():
        charge_by_resource.setdefault(charge.resource_key, []).append(charge)
    for resource in resources:
        uses = tuple(
            replace(u, ended_at=resource.ended_at, time_basis="daemon-start/observed-end")
            if u.ended_at is None and resource.ended_at is not None and resource.ended_at >= u.started_at
            else u
            for u in usage_by_resource.get(resource.key, ())
        )
        resource_charges = charge_by_resource.get(resource.key, [])
        if resource_charges and resource.ended_at is not None and resource.kind != "image":
            try:
                validate_charges(resource, tuple(resource_charges))
            except ValueError as exc:
                problems.append(f"incomplete durable pricing for {resource.name}: {exc}")
                rows.append(
                    CostRow(
                        "unattributed",
                        resource.name,
                        resource.key,
                        None,
                        None,
                        None,
                        resource.started_at.date().isoformat(),
                        Decimal(0),
                        None,
                        None,
                        "unpriced",
                        reason="durable pricing coverage is incomplete",
                    )
                )
        if not resource_charges:
            end = resource.ended_at
            start = max(resource.started_at, since) if since else resource.started_at
            known_end = end or max((u.ended_at for u in uses if u.ended_at is not None), default=None)
            if known_end is not None and known_end > resource.started_at:
                # Unknown money does not erase known run identity/duration.
                resource_charges = [
                    Charge(
                        resource.key,
                        "compute",
                        resource.started_at,
                        known_end,
                        None,
                        None,
                        "unpriced",
                        (),
                        "no durable provider price",
                    )
                ]
            if (end is None or end > start) and (end is None or not resource_charges):
                rows.append(
                    CostRow(
                        "bake" if resource.kind == "builder" else "unattributed",
                        resource.name,
                        resource.key,
                        None,
                        None,
                        resource.creator,
                        start.date().isoformat(),
                        seconds(start, end) if end else Decimal(0),
                        None,
                        None,
                        "awaiting-close" if end is None else "unpriced",
                        reason="server still open" if end is None else "no durable provider price",
                    )
                )
        for charge in resource_charges:
            if charge.key in conflicted:
                charge = replace(charge, amount=None, error="conflicting durable charges")
            assert charge.ended_at is not None
            start, end = charge.started_at, charge.ended_at
            if since is not None and since >= end:
                continue
            # Allocate the WHOLE charge before filtering: --since cannot
            # move the excluded portion of a bill into the visible window.
            parts = list(_parts(resource, uses, start, end))
            with localcontext() as context:
                context.prec = 48
                remaining = charge.amount
                duration = seconds(start, end)
                for index, (left, right, use, weight) in enumerate(parts):
                    amount = None
                    if charge.amount is not None:
                        amount = remaining if index == len(parts) - 1 else money(charge.amount * weight / duration)
                        assert remaining is not None and amount is not None
                        remaining -= amount
                    if since is not None and right <= since:
                        continue
                    if since is not None and left < since:
                        ratio = seconds(since, right) / seconds(left, right)
                        weight *= ratio
                        amount = money(amount * ratio) if amount is not None else None
                        left = since
                    category = (
                        "bake-storage"
                        if resource.kind == "image"
                        else "bake"
                        if resource.kind == "builder"
                        else "run"
                        if use
                        else "idle"
                    )
                    rows.append(
                        CostRow(
                            category,
                            resource.name,
                            resource.key,
                            use.run_id if use else None,
                            use.project if use else None,
                            use.initiator if use else resource.creator,
                            left.date().isoformat(),
                            weight,
                            amount,
                            charge.currency,
                            (
                                "estimated"
                                if resource.end_basis in OBSERVED_END_BASES or charge.status == "estimated"
                                else charge.status
                            )
                            if amount is not None
                            else "unpriced",
                            charge.component,
                            charge.error,
                        )
                    )
        for use in uses:
            if use.project is None or use.initiator is None:
                problems.append(f"unattributed project/initiator for run {use.run_id} on {resource.name}")
            if use.time_basis != "daemon":
                problems.append(f"run {use.run_id} has observation-derived duration")
    known = {r.key for r in resources}
    for charge in unique.values():
        if charge.resource_key not in known:
            problems.append(f"unattributed durable charge has no resource lifetime: {charge.resource_key}")
            assert charge.ended_at is not None
            cuts = [charge.started_at, *_days(charge.started_at, charge.ended_at), charge.ended_at]
            remaining_amount = charge.amount
            for index, (left, right) in enumerate(zip(cuts, cuts[1:], strict=False)):
                amount = None
                if charge.amount is not None:
                    amount = (
                        remaining_amount
                        if index == len(cuts) - 2
                        else money(charge.amount * seconds(left, right) / seconds(charge.started_at, charge.ended_at))
                    )
                    assert remaining_amount is not None and amount is not None
                    remaining_amount -= amount
                if since is not None and right <= since:
                    continue
                if since is not None and left < since:
                    amount = (
                        money(amount * seconds(since, right) / seconds(left, right)) if amount is not None else None
                    )
                    left = since
                rows.append(
                    CostRow(
                        "unattributed",
                        charge.resource_key,
                        charge.resource_key,
                        None,
                        None,
                        None,
                        left.date().isoformat(),
                        seconds(left, right),
                        amount,
                        charge.currency,
                        charge.status if amount is not None else "unpriced",
                        charge.component,
                        "resource history is missing",
                    )
                )
    for use in usages:
        if use.resource_key in known:
            continue
        end = use.ended_at
        start = max(use.started_at, since) if since else use.started_at
        if end is not None and end <= start:
            continue
        permanent = use.resource_key.startswith("permanent:")
        if use.project is None or use.initiator is None:
            problems.append(f"unattributed project/initiator for run {use.run_id} on {use.server}")
        for left, right in zip(
            (cuts := [start, *_days(start, end), end]) if end else [start], cuts[1:] if end else [], strict=False
        ):
            rows.append(
                CostRow(
                    "run",
                    use.server,
                    use.resource_key,
                    use.run_id,
                    use.project,
                    use.initiator,
                    left.date().isoformat(),
                    seconds(left, right),
                    None,
                    None,
                    "time-only" if permanent else "unpriced",
                    reason=None if permanent else "no matching server lifetime",
                )
            )
        if end is None:
            problems.append(f"run {use.run_id} is still open; duration and price pending")
    totals: dict[str, Decimal] = {}
    for row in rows:
        if row.amount is not None and row.currency is not None:
            totals[row.currency] = totals.get(row.currency, Decimal(0)) + row.amount
    grouped: dict[tuple, CostRow] = {}
    for row in rows:
        key = (
            row.category,
            row.server,
            row.resource_key,
            row.run_id,
            row.project,
            row.initiator,
            row.day,
            row.currency,
            row.status,
            row.component,
            row.reason,
        )
        previous = grouped.get(key)
        grouped[key] = (
            row
            if previous is None
            else replace(
                previous,
                seconds=previous.seconds + row.seconds,
                amount=previous.amount + row.amount if previous.amount is not None and row.amount is not None else None,
            )
        )
    return Report(
        tuple(grouped.values()),
        totals,
        tuple(dict.fromkeys(problems)),
        by,
        tuple(unique.values()),
        times=_timing(resources, usages, since),
    )
