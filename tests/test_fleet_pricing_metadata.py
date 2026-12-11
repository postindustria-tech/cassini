"""Sanitized live journal schema; authoritative metadata must reach pricing."""

import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from cassini import runtime
from cassini.fleet import billing, billing_service, domain, reconcile, transitions
from cassini.fleet.pricing_transport import LocalPricing
from tests.test_fleet_aws import _no_aws_configuration_of_the_developer as _no_aws_configuration_of_the_developer
from tests.test_fleet_aws import _request
from tests.test_fleet_aws import account as account
from tests.test_fleet_aws import spot as spot
from tests.test_fleet_billing_settlement import setup
from tests.test_fleet_costs import START, charge, resource


def blank():
    # Exact field shape of the captured 0.2.7 all-unpriced resource records;
    # every identity/time is synthetic, and no captured private values remain.
    return json.loads((Path(__file__).parent / "fixtures/fleet_billing_empty_resource.json").read_text())


def server(**changes):
    return replace(
        domain.CloudServer("id-1", "pool-1", "type", "zone", "fixture", START, reported=domain.Reported.ACTIVE),
        **changes,
    )


def test_closed_blank_record_accepts_richer_same_generation_without_moving_first_end():
    rich = replace(resource(), ended_at=START + timedelta(hours=3))
    history = transitions.billing_history((blank(), transitions.billing_resource_line(rich)))
    assert len(history.resources) == 1
    assert history.resources[0].server_type == "type"
    assert history.resources[0].location == "zone"
    assert history.resources[0].ended_at == START + timedelta(hours=2)


def test_closed_blank_record_accepts_real_raw_reading_metadata():
    row = {
        "entity": "server",
        "event": "transition",
        "provider": "aws",
        "pool": "pool",
        "server_id": "id-1",
        "server": "pool-1",
        "at": (START + timedelta(hours=3)).isoformat(),
        "to": "gone",
        "reading": transitions._reading(server(reported=domain.Reported.GONE), None),
    }
    history = transitions.billing_history((blank(), row))
    assert history.resources[0].server_type == "type"
    assert history.resources[0].location == "zone"
    assert history.resources[0].ended_at == START + timedelta(hours=2)


@pytest.mark.parametrize(
    "field,value",
    [("server_type", "other"), ("location", "elsewhere"), ("name", "other-name"), ("creator", "different-user")],
)
def test_known_metadata_conflict_is_reported_without_replacing_prior_money(field, value):
    old = replace(resource(), creator="known-user")
    other = replace(old, **{field: value})
    history = transitions.billing_history(
        (
            transitions.billing_resource_line(old),
            transitions.billing_charge_set_line(old, (charge(old),)),
            transitions.billing_resource_line(other),
        )
    )
    assert history.resources == (old,)
    assert history.charges[0].amount == charge(old).amount
    assert any("conflict" in issue for issue in history.issues)


def test_raw_history_keeps_generations_separate_and_never_inherits_old_type_or_end():
    first = server()
    second = replace(first, name="pool-2", created_at=START + timedelta(days=1), server_type="", location="")

    def raw(s, at, phase):
        data = transitions._reading(s, None)
        if s is second:
            data.pop("server_type")
            data.pop("location")
        return {
            "entity": "server",
            "event": "transition",
            "provider": "aws",
            "pool": "pool",
            "server_id": s.id,
            "server": s.name,
            "at": at.isoformat(),
            "to": phase,
            "reading": data,
        }

    history = transitions.billing_history(
        (raw(first, START + timedelta(hours=2), "gone"), raw(second, START + timedelta(days=1, hours=1), "active"))
    )
    assert len(history.resources) == 2
    new = next(r for r in history.resources if r.started_at == second.created_at)
    assert new.server_type == new.location == ""
    assert new.ended_at is None


def test_provider_metadata_survives_failed_workload_observation(tmp_path):
    ctx, fleet = setup(tmp_path, lambda _: pytest.fail("open resource must not price"))
    old = replace(resource(), ended_at=None, server_type="", location="")
    ctx.journal.append([transitions.billing_resource_line(old)])
    machine = domain.ephemeral_machine(server(), ctx.config.pools[0])
    view = domain.assess(machine, domain.Observation(False, error="fixture probe failure"), now=fleet.observed_at)
    assert billing_service.settle(ctx, replace(fleet, machines=(view,))) == ()
    enriched = transitions.billing_history(ctx.journal.history()).resources[0]
    assert (enriched.server_type, enriched.location) == ("type", "zone")


def test_listed_gone_provider_metadata_enriches_and_prices_closed_blank_resource(tmp_path):
    seen = []
    ctx, fleet = setup(tmp_path, lambda r: seen.append(r) or (charge(r),))
    ctx.journal.append([blank()])
    machine = domain.ephemeral_machine(server(reported=domain.Reported.GONE), ctx.config.pools[0])
    assert billing_service.settle(ctx, replace(fleet, gone=(machine,))) == ()
    assert len(seen) == 1 and (seen[0].server_type, seen[0].location) == ("type", "zone")
    assert transitions.billing_history(ctx.journal.history()).resources[0].server_type == "type"


def witness_reply(r, **changes):
    facts = {
        "server_id": r.server_id,
        "name": r.name,
        "created_at": r.started_at.isoformat(),
        "server_type": "type",
        "location": "zone",
        "dimensions": {},
    }
    facts.update(changes)
    return {"version": 1, "gone": True, "facts": facts}


def test_fixed_witness_fills_type_and_location_and_preserves_frozen_end(monkeypatch, tmp_path):
    r = replace(resource(), server_type="", location="")
    monkeypatch.setattr(
        runtime,
        "price_fleet_resource",
        lambda *_a, **_k: runtime.CompletedProcess([], 0, json.dumps(witness_reply(r)), ""),
    )
    enriched = LocalPricing(tmp_path / "config").witness(r, START + timedelta(hours=3), timeout_s=1)
    assert (enriched.server_type, enriched.location) == ("type", "zone")
    assert enriched.ended_at == r.ended_at


@pytest.mark.parametrize(
    "field,value", [("server_type", None), ("server_type", 123), ("location", []), ("created_at", False)]
)
def test_fixed_witness_rejects_nonstring_metadata(monkeypatch, tmp_path, field, value):
    r = replace(resource(), server_type="", location="")
    monkeypatch.setattr(
        runtime,
        "price_fleet_resource",
        lambda *_a, **_k: runtime.CompletedProcess([], 0, json.dumps(witness_reply(r, **{field: value})), ""),
    )
    with pytest.raises(ValueError):
        LocalPricing(tmp_path / "config").witness(r, START + timedelta(hours=3), timeout_s=1)


def test_successful_provider_clock_create_captures_billing_before_any_probe(tmp_path):
    ctx, _ = setup(tmp_path, lambda _: ())
    errors = []
    asking = reconcile._Asking(ctx.journal, "fixture", "op", "pool-1", ctx.config.pools[0], None, errors)
    asking.intent()
    asking.result(server(), None)
    rows = ctx.journal.history()
    assert any(r.get("event") == "billing-resource" for r in rows)
    assert errors == []
    assert transitions.billing_history(rows).resources[0].server_type == "type"


def test_merge_keeps_earliest_compute_witness_and_rejects_other_generation():
    start = resource()
    early = replace(
        start,
        dimensions={
            "compute-ended-at": (START + timedelta(minutes=5)).isoformat(),
            "interruption-cause": "provider",
            "product": "Linux/UNIX",
        },
    )
    late = replace(
        start,
        dimensions={
            "compute-ended-at": (START + timedelta(hours=1)).isoformat(),
            "interruption-cause": "user",
            "product": "Linux/UNIX",
        },
    )
    merged = billing.merge_resource(early, late)
    assert merged.dimensions["compute-ended-at"] == early.dimensions["compute-ended-at"]
    assert merged.dimensions["interruption-cause"] == "provider"
    with pytest.raises(ValueError, match="generation"):
        billing.merge_resource(early, replace(late, started_at=START + timedelta(seconds=1)))


@pytest.mark.parametrize("closed", [False, True])
def test_only_open_positive_stop_receipt_can_resolve_prior_uncertainty(closed):
    old = replace(
        resource(),
        ended_at=resource().ended_at if closed else None,
        dimensions={"compute-lifetime-uncertain": "previous stop not timed"},
    )
    facts = {
        "compute-ended-at": (START + timedelta(minutes=5)).isoformat(),
        "interruption-cause": "user",
        "product": "Linux/UNIX",
        "created-at-basis": "provider-launch-time",
    }
    fresh = replace(old, dimensions=facts)
    merged = billing.merge_resource(old, fresh)
    assert ("compute-lifetime-uncertain" in merged.dimensions) is closed


def test_sparse_raw_receipt_cannot_cross_multiple_known_generations():
    first = resource()
    second = replace(first, started_at=START + timedelta(days=1), ended_at=None)
    row = {
        "event": "transition",
        "entity": "server",
        "provider": "aws",
        "pool": "pool",
        "server_id": "id-1",
        "server": "pool-1",
        "at": (START + timedelta(days=2)).isoformat(),
        "to": "gone",
        "reading": {},
    }
    history = transitions.billing_history(
        (transitions.billing_resource_line(first), transitions.billing_resource_line(second), row)
    )
    assert len(history.resources) == 2
    assert next(r for r in history.resources if r.key == second.key).ended_at is None
    assert any("generation" in issue for issue in history.issues)


def test_provisional_aws_create_clock_is_not_published_as_exact_resource(tmp_path):
    ctx, _ = setup(tmp_path, lambda _: ())
    asking = reconcile._Asking(ctx.journal, "fixture", "op", "pool-1", ctx.config.pools[0], None, [])
    asking.intent()
    asking.result(server(billing_dimensions={"created-at-basis": "observed-create-response"}), None)
    assert not any(row.get("event") == "billing-resource" for row in ctx.journal.history())


def test_snapshot_conflict_is_durable_and_known_money_is_not_repriced(tmp_path):
    ctx, fleet = setup(tmp_path, lambda _: pytest.fail("known money must not be repriced"))
    r = resource()
    ctx.journal.append([transitions.billing_resource_line(r), transitions.billing_charge_set_line(r, (charge(r),))])
    machine = domain.ephemeral_machine(server(server_type="contradictory"), ctx.config.pools[0])
    view = domain.assess(machine, domain.Observation(False, error="fixture failure"), now=fleet.observed_at)
    assert any("conflict" in error for error in billing_service.settle(ctx, replace(fleet, machines=(view,))))
    history = transitions.billing_history(ctx.journal.history())
    assert history.charges[0].amount == charge(r).amount
    assert any("conflict" in issue for issue in history.issues)


@pytest.mark.parametrize("dimension", ["market", "region", "root-type", "root-gb"])
def test_immutable_price_dimension_conflict_is_refused(dimension):
    previous = replace(resource(), dimensions={dimension: "known"})
    with pytest.raises(ValueError, match="conflict"):
        billing.merge_resource(previous, replace(previous, dimensions={dimension: "different"}))


def test_provisional_raw_aws_reply_never_becomes_a_second_exact_generation(tmp_path):
    ctx, _ = setup(tmp_path, lambda _: ())
    asking = reconcile._Asking(ctx.journal, "fixture", "op", "pool-1", ctx.config.pools[0], None, [])
    asking.intent()
    observed = START + timedelta(seconds=1)
    asking.result(
        server(created_at=observed, billing_dimensions={"created-at-basis": "observed-create-response"}), None
    )
    before = transitions.billing_history(ctx.journal.history())
    assert before.resources == ()
    assert any("provider launch clock" in issue for issue in before.issues)
    actual = server(billing_dimensions={"created-at-basis": "provider-launch-time"})
    row = {
        "entity": "server",
        "event": "adopted",
        "provider": "aws",
        "pool": "pool",
        "server_id": "id-1",
        "server": "pool-1",
        "at": (START + timedelta(minutes=1)).isoformat(),
        "to": "active",
        "reading": transitions._reading(actual, None),
    }
    ctx.journal.append([row])
    after = transitions.billing_history(ctx.journal.history())
    assert len(after.resources) == 1 and after.resources[0].started_at == START
    assert not any("provisional" in issue for issue in after.issues)


def test_malformed_provider_metadata_returns_pricing_error_instead_of_crashing(tmp_path):
    ctx, fleet = setup(tmp_path, lambda _: pytest.fail("invalid metadata must not price"))
    ctx.journal.path.write_text("")
    machine = domain.ephemeral_machine(server(server_type=None), ctx.config.pools[0])
    view = domain.assess(machine, domain.Observation(False, error="fixture failure"), now=fleet.observed_at)
    assert any("metadata refused" in error for error in billing_service.settle(ctx, replace(fleet, machines=(view,))))


def test_actual_aws_create_reply_then_actual_read_has_only_provider_clock_generation(tmp_path, account, spot):
    created = spot.create_server(_request())
    assert created.billing_dimensions["created-at-basis"] == "observed-create-response"
    ctx, _ = setup(tmp_path, lambda _: ())
    asking = reconcile._Asking(ctx.journal, "fixture", "op", created.name, ctx.config.pools[0], None, [])
    asking.intent()
    asking.result(created, None)
    assert transitions.billing_history(ctx.journal.history()).resources == ()
    actual = spot.read_server(created.id, created.created_at)
    assert actual.billing_dimensions["created-at-basis"] == "provider-launch-time"
    ctx.journal.append(
        [
            {
                "event": "adopted",
                "entity": "server",
                "provider": "aws",
                "pool": "pool",
                "server_id": actual.id,
                "server": actual.name,
                "to": "active",
                "reading": transitions._reading(actual, None),
            }
        ]
    )
    after = transitions.billing_history(ctx.journal.history())
    assert len(after.resources) == 1 and after.resources[0].started_at == actual.created_at
    assert not any("provisional" in issue for issue in after.issues)


def test_merge_refuses_contradictory_compute_and_resource_end_order():
    previous = resource()
    current = replace(
        previous,
        dimensions={
            "compute-ended-at": (START + timedelta(minutes=10)).isoformat(),
            "resource-ended-at": (START + timedelta(minutes=5)).isoformat(),
        },
    )
    with pytest.raises(ValueError, match="clock"):
        billing.merge_resource(previous, current)


@pytest.mark.parametrize("after_closed", [False, True])
def test_sparse_raw_receipt_without_creation_clock_cannot_add_price_metadata(after_closed):
    previous = replace(resource(), server_type="", location="")
    at = START + timedelta(days=1) if after_closed else START + timedelta(minutes=30)
    row = {
        "event": "transition",
        "entity": "server",
        "provider": "aws",
        "pool": "pool",
        "server_id": "id-1",
        "server": "pool-1",
        "at": at.isoformat(),
        "to": "active",
        "reading": {"server_type": "unbound-type", "location": "unbound-location"},
    }
    history = transitions.billing_history((transitions.billing_resource_line(previous), row))
    assert history.resources == (previous,)
    assert any("creation clock" in issue for issue in history.issues)


def test_malformed_raw_dimensions_are_isolated_before_a_valid_receipt():
    good = {
        "event": "transition",
        "entity": "server",
        "provider": "aws",
        "pool": "pool",
        "server_id": "id-1",
        "server": "pool-1",
        "to": "active",
        "reading": transitions._reading(server(), None),
    }
    bad = {**good, "reading": {**good["reading"], "billing_dimensions": ["unexpected"]}}
    history = transitions.billing_history((bad, good))
    assert len(history.resources) == 1 and history.resources[0].server_type == "type"
    assert any("dimensions" in issue for issue in history.issues)
