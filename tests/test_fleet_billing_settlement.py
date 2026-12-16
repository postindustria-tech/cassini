"""Durable retry and attribution behavior on real temporary JSONL journals."""

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from cassini import initiator, runtime
from cassini.fleet import billing_service, costs, transitions
from cassini.fleet.billing import Charge
from cassini.fleet.config import FleetConfig
from cassini.fleet.domain import (
    AwsOptions,
    CloudServer,
    Kind,
    Machine,
    Market,
    Observation,
    ObservedRun,
    Pool,
    Provider,
    assess,
)
from cassini.fleet.inventory import FleetStatus
from cassini.fleet.journal import JsonlJournal
from cassini.fleet.ports import CloudImage
from cassini.fleet.pricing_transport import LocalPricing
from tests.test_fleet_costs import START, charge, resource


def setup(tmp_path, price):
    journal = JsonlJournal(tmp_path / "fleet-journal.jsonl")
    pool = Pool(
        "pool", 1, 1, ("type",), ("zone",), "image", provider=Provider.AWS, aws=AwsOptions("fixture", Market.SPOT)
    )
    config = FleetConfig(tmp_path / "fleet.toml", (), (pool,))
    ctx = SimpleNamespace(config=config, journal=journal, providers=lambda _: SimpleNamespace(price_server=price))
    return ctx, FleetStatus(config.path, START + timedelta(hours=2), (), ctx, (pool,))


def test_price_failure_retry_rotation_and_later_reports_never_repeat_api(tmp_path):
    calls = []
    r = resource()

    def price(given):
        calls.append(given)
        if len(calls) == 1:
            raise RuntimeError("pricing unavailable")
        return (charge(given),)

    ctx, fleet = setup(tmp_path, price)
    ctx.journal.append([transitions.billing_resource_line(r)])
    assert billing_service.settle(ctx, fleet)
    assert not costs.account(
        *(lambda h: (h.resources, h.usages, h.charges))(transitions.billing_history(ctx.journal.history()))
    ).complete
    assert billing_service.settle(ctx, replace(fleet, observed_at=fleet.observed_at + timedelta(days=1))) == ()
    # Rotate bytes after success: the next controller still sees the charge.
    rotated = ctx.journal.path.with_name("fleet-journal.20261126T000000Z.jsonl")
    ctx.journal.path.rename(rotated)
    ctx.journal.path.write_text('{"event":"carried","entity":"server","server_id":"id-1","to":"gone"}\n')
    assert billing_service.settle(ctx, fleet) == ()
    history = transitions.billing_history(ctx.journal.history())
    assert len(history.charges) == 1
    assert history.charges[0].amount == Decimal("7.20")
    assert calls == [r, r]  # terminal end did not become the retry's clock
    assert costs.account(history.resources, history.usages, history.charges).totals == {"USD": Decimal("7.20")}


def test_partially_priced_root_retry_preserves_prior_compute_amount(tmp_path):
    r = resource()
    calls = []

    def price(given):
        calls.append(given)
        return (
            charge(given, "7.20" if len(calls) == 1 else "99.00"),
            Charge(
                given.key,
                "root-storage",
                given.started_at,
                given.ended_at,
                None if len(calls) == 1 else Decimal("0.10"),
                "USD",
                "fixture",
                (),
                "retry" if len(calls) == 1 else None,
            ),
        )

    ctx, fleet = setup(tmp_path, price)
    ctx.journal.append([transitions.billing_resource_line(r)])
    assert billing_service.settle(ctx, fleet)
    assert billing_service.settle(ctx, fleet) == ()
    assert billing_service.settle(ctx, fleet) == ()
    history = transitions.billing_history(ctx.journal.history())
    assert len(calls) == 2
    assert not history.issues
    assert costs.account(history.resources, (), history.charges).totals == {"USD": Decimal("7.30")}


def test_warm_user_and_permanent_usage_are_recorded_from_actual_run(tmp_path):
    ctx, fleet = setup(tmp_path, lambda _: ())
    ctx.journal.path.write_text("")
    user = initiator.of("alice@example.test")
    run = ObservedRun(
        "wid",
        "run",
        "idle",
        run_id="run-1",
        started_at=START,
        finished_at=START + timedelta(minutes=5),
        project="alpha",
        initiator=user.identifier,
        canonical_identity=user.canonical,
    )
    machine = Machine("example", Kind.PERMANENT, "example", 2)
    view = assess(machine, Observation(True, (run,)), now=START + timedelta(minutes=5))
    fleet = replace(fleet, machines=(view,))
    assert billing_service.settle(ctx, fleet) == ()
    before = ctx.journal.path.read_bytes()
    assert billing_service.settle(ctx, fleet) == ()
    assert ctx.journal.path.read_bytes() == before
    history = transitions.billing_history(ctx.journal.history())
    assert history.usages[0].canonical_identity == "alice@example.test"
    report = costs.account(history.resources, history.usages, history.charges)
    assert report.rows[0].seconds == 300
    assert report.rows[0].status == "time-only"


def test_initiator_is_label_safe_stable_and_separate_from_permissions():
    alice = initiator.of("alice@example.test")
    assert alice == initiator.of("alice@example.test")
    assert alice.identifier != initiator.of("bob@example.test").identifier
    assert len(alice.identifier) <= 63
    assert all(c.islower() or c.isdigit() or c == "-" for c in alice.identifier)
    assert initiator.of(None) is None
    assert initiator.system("controller").canonical == "system:controller"
    assert initiator.system("bake").canonical == "system:bake"


def test_image_backfill_is_bounded_daily_unpriced_and_only_while_witnessed(tmp_path):
    ctx, fleet = setup(tmp_path, lambda _: pytest.fail("image size unknown; no compute API"))
    ctx.journal.path.write_text("")
    image = CloudImage("ami-1", "bake-image", START - timedelta(days=30), ready=True)
    assert billing_service.settle(ctx, fleet, ((ctx.config.pools[0], image),)) == ()
    history = transitions.billing_history(ctx.journal.history())
    assert len(history.charges) == 7
    assert all(charge.component == "image-storage" and charge.amount is None for charge in history.charges)
    before = len(history.charges)
    billing_service.settle(ctx, replace(fleet, observed_at=fleet.observed_at + timedelta(days=30)), ())
    assert len(transitions.billing_history(ctx.journal.history()).charges) == before


def test_reused_provider_id_matches_exact_current_creation_not_history_order(tmp_path):
    ctx, fleet = setup(tmp_path, lambda _: ())
    old = resource()
    current = replace(old, started_at=START + timedelta(days=1), ended_at=None, creator="new-creator")
    # Deliberately append the old generation LAST: ordering is no identity.
    ctx.journal.append(
        [
            transitions.billing_resource_line(current),
            transitions.billing_resource_line(old),
            transitions.billing_charge_line(charge(old)),
        ]
    )
    server = CloudServer(old.server_id, old.name, old.server_type, old.location, "fixture", current.started_at)
    machine = Machine(old.name, Kind.EPHEMERAL, old.name, 1, server=server, pool="pool")
    run = ObservedRun(
        "wid",
        "run",
        "idle",
        run_id="new-run",
        started_at=current.started_at,
        finished_at=current.started_at + timedelta(minutes=5),
        project="new-project",
        initiator="new-user",
    )
    view = assess(machine, Observation(True, (run,)), now=current.started_at + timedelta(minutes=5))
    billing_service.settle(ctx, replace(fleet, machines=(view,)))
    history = transitions.billing_history(ctx.journal.history())
    usage = next(u for u in history.usages if u.run_id == "new-run")
    assert usage.resource_key == current.key
    assert usage.resource_key != old.key


@pytest.mark.parametrize("priced_first", [True, False])
def test_exact_builder_receipt_and_observed_pricing_can_race(tmp_path, priced_first):
    fallback = replace(resource(), kind="builder", ended_at=START + timedelta(minutes=130))
    exact = replace(fallback, ended_at=START + timedelta(minutes=75), end_basis="provider-delete-action")
    charge_set = transitions.billing_charge_set_line(fallback, (charge(fallback, "3.00"),))
    ctx, fleet = setup(tmp_path, lambda proposed: (charge(proposed, "2.00"),))
    ctx.journal.append([transitions.billing_resource_line(fallback)])
    if priced_first:
        ctx.journal.append_billing_set(charge_set)
    else:
        ctx.journal.append_billing_set(
            transitions.billing_charge_set_line(
                fallback, (replace(charge(fallback), amount=None, error="catalogue offline"),)
            )
        )
    ctx.journal.append([transitions.billing_resource_line(exact)] * 2)
    if not priced_first:
        ctx.journal.append_billing_set(charge_set)
    for _ in range(2):
        assert billing_service.settle(ctx, fleet) == ()
    history = transitions.billing_history(ctx.journal.history())
    assert history.resources == ((fallback,) if priced_first else (exact,))
    [settled] = history.charges
    assert settled.amount == Decimal("3.00" if priced_first else "2.00")
    assert settled.ended_at == (fallback.ended_at if priced_first else exact.ended_at)
    assert not history.issues


@pytest.mark.parametrize("stale_stop", [True, False])
def test_delayed_aws_builder_witness_preserves_the_compute_stop(monkeypatch, tmp_path, stale_stop):
    stop = START + timedelta(minutes=30)
    deleted = stop + timedelta(minutes=15)
    observed = deleted + timedelta(hours=2)
    open_builder = replace(resource(), kind="builder", ended_at=None, dimensions={"compute-ended-at": stop.isoformat()})
    clock = stop if stale_stop else deleted
    payload = {
        "version": 1,
        "gone": True,
        "facts": {
            "server_id": open_builder.server_id,
            "name": open_builder.name,
            "created_at": START.isoformat(),
            "server_type": open_builder.server_type,
            "location": open_builder.location,
            "dimensions": {"compute-ended-at": clock.isoformat(), "resource-ended-at": clock.isoformat()},
        },
    }
    monkeypatch.setattr(
        runtime, "price_fleet_resource", lambda *_a, **_kw: runtime.CompletedProcess([], 0, json.dumps(payload), "")
    )

    closed = LocalPricing(tmp_path / "fleet.toml").witness(open_builder, observed, timeout_s=1)

    assert closed is not None
    assert closed.dimensions["compute-ended-at"] == stop.isoformat()
    assert closed.ended_at == (observed if stale_stop else deleted)
    assert closed.end_basis == ("observed-gone" if stale_stop else "provider-termination")
