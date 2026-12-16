"""Provider-neutral billing evidence. Amounts/rates use Decimal, never floats.

A charge is a net catalogue calculation, not an invoice: taxes, credits and
provider rounding remain reconciliation evidence. Decimal calculations are
rounded once to 12 fractional currency places, HALF_EVEN. Allocation gives
the final interval the residual, so no charge is lost or manufactured.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from types import MappingProxyType

QUANTUM = Decimal("0.000000000001")
MAX_CHARGES = 4096
MAX_ENVELOPE_BYTES = 4 * 1024 * 1024
OBSERVED_END_BASES = frozenset({"observed-gone", "observed-termination"})
_BUILDER_END_PRIORITY = {"observed-termination": 1, "provider-termination": 2, "provider-delete-action": 2}


def money(value: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = 48
        return value.quantize(QUANTUM, rounding=ROUND_HALF_EVEN)


def seconds(start: datetime, end: datetime) -> Decimal:
    delta = end - start
    return Decimal(delta.days * 86400 + delta.seconds) + Decimal(delta.microseconds) / 1000000


def merge_dimensions(previous: Mapping[str, str], current: Mapping[str, str]) -> dict[str, str]:
    """Keep a compute clock and its cause/product as one witnessed fact.

    Fleet instances are never restarted. A later delete ends disk storage,
    while an earlier positively witnessed power-off ends compute billing.
    """
    merged = {**previous, **current}
    earlier = previous.get("compute-ended-at")
    later = current.get("compute-ended-at")
    if earlier and later and datetime.fromisoformat(earlier) < datetime.fromisoformat(later):
        for field in ("compute-ended-at", "interruption-cause", "product"):
            if field in previous:
                merged[field] = previous[field]
            else:
                merged.pop(field, None)
    return merged


@dataclass(frozen=True)
class Resource:
    provider: str
    pool: str
    server_id: str
    name: str
    started_at: datetime
    ended_at: datetime | None
    server_type: str
    location: str
    kind: str = "server"
    dimensions: Mapping[str, str] = field(default_factory=dict, hash=False)
    creator: str | None = None
    end_basis: str = "observed-gone"

    def __post_init__(self) -> None:
        if not all(isinstance(value, str) for value in (self.name, self.server_type, self.location)) or (
            self.creator is not None and not isinstance(self.creator, str)
        ):
            raise ValueError("billing resource metadata must use exact strings")
        if not isinstance(self.dimensions, Mapping) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in self.dimensions.items()
        ):
            raise ValueError("billing dimensions must be exact strings")
        object.__setattr__(self, "dimensions", MappingProxyType(dict(self.dimensions)))
        if self.started_at.tzinfo is None or (
            self.ended_at is not None and (self.ended_at.tzinfo is None or self.ended_at < self.started_at)
        ):
            raise ValueError("billing resource must have an ordered aware lifetime")
        object.__setattr__(self, "started_at", self.started_at.astimezone(timezone.utc))
        if self.ended_at is not None:
            object.__setattr__(self, "ended_at", self.ended_at.astimezone(timezone.utc))

    @property
    def key(self) -> str:
        # Provider/account scope is captured in dimensions when available;
        # pool disambiguates legacy numeric IDs of separate provider accounts.
        return "/".join((self.provider, self.pool, self.kind, self.server_id, self.started_at.isoformat()))


def merge_resource(previous: Resource, current: Resource, *, prefer_termination: bool = False) -> Resource:
    """Fill missing facts of one exact generation; never rewrite known facts.

    Closure is frozen independently of enrichment. Lifecycle dimensions keep
    the earliest positive compute witness and its cause/product together.
    A later GONE clock cannot resolve an earlier unwitnessed power-off.
    """
    if previous.key != current.key:
        raise ValueError("billing metadata names a different resource generation")
    for name, old, fresh in (
        ("name", previous.name, current.name),
        ("server_type", previous.server_type, current.server_type),
        ("location", previous.location, current.location),
        ("creator", previous.creator, current.creator),
    ):
        if old and fresh and old != fresh:
            raise ValueError(f"conflicting billing metadata: {name}")
    lifecycle = {
        "compute-ended-at",
        "resource-ended-at",
        "interruption-cause",
        "compute-lifetime-uncertain",
        "created-at-basis",
    }
    fresh_dimensions = {key: value for key, value in current.dimensions.items() if value}
    for key, value in fresh_dimensions.items():
        if key not in lifecycle and previous.dimensions.get(key) and previous.dimensions[key] != value:
            raise ValueError(f"conflicting billing metadata dimension: {key}")
    dimensions = merge_dimensions(previous.dimensions, fresh_dimensions)
    if previous.dimensions.get("created-at-basis") == "provider-launch-time":
        dimensions["created-at-basis"] = "provider-launch-time"
    # Builder cleanup can race with the ordinary gone observer. Until a
    # price has been published, prefer the closer terminal witness.
    use_current_end = previous.ended_at is None or (
        prefer_termination
        and previous.kind == "builder"
        and current.ended_at is not None
        and _BUILDER_END_PRIORITY.get(current.end_basis, 0) > _BUILDER_END_PRIORITY.get(previous.end_basis, 0)
    )
    ended_at = current.ended_at if use_current_end else previous.ended_at
    for key in ("compute-ended-at", "resource-ended-at"):
        if dimensions.get(key):
            clock = datetime.fromisoformat(dimensions[key])
            if clock.tzinfo is None or clock <= previous.started_at or (ended_at is not None and clock > ended_at):
                raise ValueError(f"conflicting billing metadata clock: {key}")
    if (
        dimensions.get("compute-ended-at")
        and dimensions.get("resource-ended-at")
        and (
            datetime.fromisoformat(dimensions["compute-ended-at"])
            > datetime.fromisoformat(dimensions["resource-ended-at"])
        )
    ):
        raise ValueError("conflicting billing metadata clocks: compute ends after resource")
    if (
        previous.ended_at is None
        and current.ended_at is None
        and fresh_dimensions.get("created-at-basis") == "provider-launch-time"
        and fresh_dimensions.get("compute-ended-at")
        and fresh_dimensions.get("product") == "Linux/UNIX"
        and fresh_dimensions.get("interruption-cause") in {"user", "provider"}
        and not fresh_dimensions.get("resource-ended-at")
        and not fresh_dimensions.get("compute-lifetime-uncertain")
    ):
        dimensions.pop("compute-lifetime-uncertain", None)
    return replace(
        previous,
        name=previous.name or current.name,
        server_type=previous.server_type or current.server_type,
        location=previous.location or current.location,
        creator=previous.creator or current.creator,
        ended_at=ended_at,
        dimensions=dimensions,
        end_basis=current.end_basis if use_current_end else previous.end_basis,
    )


def builder_end_from_read(resource: Resource, dimensions: dict[str, str], observed_at: datetime) -> datetime | None:
    """Validate the AWS resource clock in a later terminal observation.

    DescribeInstances can retain the stop timestamp after an instance is
    terminated. Keep an earlier witnessed compute clock independently.
    """
    if resource.kind != "builder":
        return None
    raw = dimensions.pop("resource-ended-at", None)
    if raw is None:
        return None
    terminal = datetime.fromisoformat(raw)
    if terminal.tzinfo is None or not resource.started_at < terminal <= observed_at:
        raise ValueError("billing witness returned an invalid provider terminal clock")
    compute = resource.dimensions.get("compute-ended-at")
    return terminal if compute is None or terminal > datetime.fromisoformat(compute) else None


@dataclass(frozen=True)
class Charge:
    resource_key: str
    component: str
    started_at: datetime
    ended_at: datetime | None
    amount: Decimal | None
    currency: str | None
    rule: str
    rates: tuple[tuple[str, str], ...]
    error: str | None = None
    provenance: str = "provider-catalogue"
    quoted_at: datetime | None = None
    status: str = "computed"

    def __post_init__(self) -> None:
        if (self.error is not None and not isinstance(self.error, str)) or any(
            len(pair) != 2 or not all(isinstance(value, str) for value in pair) for pair in self.rates
        ):
            raise ValueError("charge errors and rate evidence must use exact strings")
        if self.status not in {"computed", "estimated", "bill-reconciled"}:
            raise ValueError("unknown billing calculation status")
        if self.amount is not None and (
            not self.amount.is_finite() or self.amount < 0 or self.currency not in {"USD", "EUR"}
        ):
            raise ValueError("charge requires finite nonnegative money and explicit USD/EUR")
        if self.started_at.tzinfo is None or self.ended_at is None or self.ended_at <= self.started_at:
            raise ValueError("charge requires a positive aware period")
        if self.amount is None and not self.error:
            raise ValueError("unpriced charge must say why")

    @property
    def key(self) -> tuple[str, str, datetime, datetime | None]:
        return self.resource_key, self.component, self.started_at, self.ended_at


def validate_charges(resource: Resource, charges: tuple[Charge, ...]) -> None:
    """The parent refuses partial/misbound worker output before journalling."""
    if not charges or len(charges) > MAX_CHARGES or resource.ended_at is None:
        raise ValueError("pricing response requires a bounded closed charge set")
    for charge in charges:
        if (
            charge.resource_key != resource.key
            or charge.started_at < resource.started_at
            or charge.ended_at is None
            or charge.ended_at > resource.ended_at
        ):
            raise ValueError("pricing response names a different resource or period")
    compute = sorted((c for c in charges if c.component == "compute"), key=lambda c: c.started_at)
    cursor = resource.started_at
    for charge in compute:
        if charge.started_at != cursor:
            raise ValueError("pricing response has a gap/overlap in compute coverage")
        assert charge.ended_at is not None
        cursor = charge.ended_at
    if cursor != resource.ended_at:
        raise ValueError("pricing response has incomplete compute coverage")


@dataclass(frozen=True)
class Usage:
    resource_key: str
    server: str
    wid: str
    run_id: str
    started_at: datetime
    ended_at: datetime | None
    project: str | None
    initiator: str | None
    canonical_identity: str | None = None
    time_basis: str = "daemon"

    def __post_init__(self) -> None:
        if any(
            value is not None and not isinstance(value, str)
            for value in (self.project, self.initiator, self.canonical_identity)
        ):
            raise ValueError("billing usage identity/project metadata must be strings")
        if self.started_at.tzinfo is None or (
            self.ended_at is not None and (self.ended_at.tzinfo is None or self.ended_at < self.started_at)
        ):
            raise ValueError("run usage must have an ordered aware period")
        object.__setattr__(self, "started_at", self.started_at.astimezone(timezone.utc))
        if self.ended_at is not None:
            object.__setattr__(self, "ended_at", self.ended_at.astimezone(timezone.utc))


@dataclass(frozen=True)
class History:
    resources: tuple[Resource, ...] = ()
    usages: tuple[Usage, ...] = ()
    charges: tuple[Charge, ...] = ()
    issues: tuple[str, ...] = ()
    recorded_resources: frozenset[str] = frozenset()
    settlement_cursor: str | None = None
    incomplete_usages: frozenset[tuple[str, str, str]] = frozenset()
    complete_sets: frozenset[str] = frozenset()


@dataclass(frozen=True)
class CostRow:
    """Legacy component bookkeeping, not the public timing projection.

    seconds is the cloud component's allocation weight; old permanent
    time-only rows retain elapsed bookkeeping. Report.times alone defines
    elapsed and allocated machine time consistently; this field is not wired.
    """

    category: str
    server: str
    resource_key: str
    run_id: str | None
    project: str | None
    initiator: str | None
    day: str
    seconds: Decimal
    amount: Decimal | None
    currency: str | None
    status: str
    component: str = "compute"
    reason: str | None = None


@dataclass(frozen=True)
class TimeRow:
    """One canonical interval total per logical run/resource and UTC day.

    Elapsed sums each run's recorded start-to-finish interval independently
    of overlap. Machine allocation shares known intervals equally. Neither
    quantity repeats for prices, currencies or storage components. Unknown
    totals are None, including an open run whose end money allocation imputes.
    Idle/bake elapsed is its resource interval; storage has no machine time.
    """

    category: str
    server: str
    resource_key: str
    run_id: str | None
    project: str | None
    initiator: str | None
    day: str
    elapsed_seconds: Decimal | None
    allocated_machine_seconds: Decimal | None
    time_status: str = "known"


def known_seconds_sum(left: Decimal | None, right: Decimal | None) -> Decimal | None:
    """A partly unknown duration is unknown, never a fabricated zero total."""
    return left + right if left is not None and right is not None else None


def machine_time_shares(duration: Decimal, count: int) -> tuple[Decimal, ...]:
    """Equal shares to 12 fractional seconds, last receives exact residual."""
    with localcontext() as context:
        context.prec = 48
        share = (duration / count).quantize(QUANTUM, rounding=ROUND_HALF_EVEN)
        return (share,) * (count - 1) + (duration - share * (count - 1),)


def combined_time_status(left: str, right: str) -> str:
    return "incomplete" if "incomplete" in {left, right} else "observed" if "observed" in {left, right} else "known"


@dataclass(frozen=True)
class Report:
    rows: tuple[CostRow, ...]
    totals: Mapping[str, Decimal]
    issues: tuple[str, ...] = ()
    by: str = "run"
    charges: tuple[Charge, ...] = ()
    backup_configured: bool | None = None
    times: tuple[TimeRow, ...] = ()

    @property
    def complete(self) -> bool:
        return (
            not self.issues
            and all(row.time_status != "incomplete" for row in self.times)
            and all(row.status in {"computed", "estimated", "bill-reconciled", "time-only"} for row in self.rows)
        )
