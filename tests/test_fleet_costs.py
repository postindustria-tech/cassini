"""Hand-accounted bills exercise the public report, without any provider access."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from cassini import initiator as billing_identity
from cassini.fleet import costs, transitions
from cassini.fleet.billing import Charge, Resource, Usage

START = datetime(2026, 11, 25, tzinfo=timezone.utc)


def resource(provider="aws", hours=2, **kw):
    return Resource(provider, "pool", "id-1", "pool-1", START, START + timedelta(hours=hours), "type", "zone", **kw)


def charge(r, amount="7.20", currency="USD"):
    return Charge(r.key, "compute", r.started_at, r.ended_at, Decimal(amount), currency, "fixture", ())


def use(r, run, start, end, project="alpha", initiator="u-alice"):
    user = billing_identity.of(initiator)
    return Usage(
        r.key,
        r.name,
        "wid",
        run,
        START + timedelta(minutes=start),
        START + timedelta(minutes=end),
        project,
        user.identifier if user is not None else None,
        user.canonical if user is not None else None,
    )


def test_concurrent_usage_and_idle_conserve_bill_separate_from_creator():
    r = resource()
    # 0..30 idle; 30..60 Alice; 60..90 Alice+Bob; 90..120 Bob.
    done = costs.account((r,), (use(r, "alice", 30, 90), use(r, "bob", 60, 120, "beta", "u-bob")), (charge(r),))
    amounts = {(row.category, row.run_id): row.amount for row in done.rows}
    assert amounts == {
        ("idle", None): Decimal("1.80"),
        ("run", "alice"): Decimal("2.70"),
        ("run", "bob"): Decimal("2.70"),
    }
    assert done.totals == {"USD": Decimal("7.20")}


def test_currencies_never_convert_or_sum_together():
    a, b = resource(), resource("hetzner")
    done = costs.account((a, b), (), (charge(a), charge(b, "3.19", "EUR")))
    assert done.totals == {"USD": Decimal("7.20"), "EUR": Decimal("3.19")}


def test_missing_price_and_identity_are_explicit_not_zero():
    r = resource()
    done = costs.account((r,), (use(r, "old", 0, 120, None, None),), ())
    assert not done.complete
    assert done.totals == {}
    assert any(row.amount is None and row.status == "unpriced" for row in done.rows)
    assert any("unattributed" in issue for issue in done.issues)


def test_permanent_usage_has_duration_and_no_invented_money():
    usage = Usage("permanent:example", "example", "wid", "run", START, START + timedelta(minutes=5), "alpha", "u-alice")
    done = costs.account((), (usage,), ())
    assert done.totals == {}
    assert len(done.rows) == 1
    assert done.rows[0].seconds == Decimal(300)
    assert done.rows[0].status == "time-only"
    assert done.rows[0].amount is None


def test_duplicate_prices_are_not_charged_twice_and_conflicts_are_visible():
    r = resource()
    c = charge(r)
    assert costs.account((r,), (), (c, c)).totals == {"USD": Decimal("7.20")}
    conflict = costs.account((r,), (), (c, charge(r, "8.20")))
    assert not conflict.complete
    assert any("conflicting" in issue for issue in conflict.issues)


def test_utc_day_and_since_filter_allocate_only_the_intersection():
    r = resource(hours=48)
    done = costs.account((r,), (), (charge(r, "48"),), since=START + timedelta(days=1), by="day")
    assert done.totals == {"USD": Decimal(24)}
    assert {row.day for row in done.rows} == {"2026-11-26"}


@pytest.mark.parametrize("count", [3, 7, 11])
def test_decimal_residual_assignment_preserves_every_quantum(count):
    r = resource(hours=1)
    done = costs.account((r,), tuple(use(r, str(n), 0, 60) for n in range(count)), (charge(r, "0.01"),))
    assert sum(row.amount for row in done.rows) == Decimal("0.01")


def test_rotation_carry_and_price_retry_are_semantic_duplicates():
    r = resource()
    facts = transitions.billing_resource_line(r)
    priced = transitions.billing_charge_line(charge(r))
    carried = {"entity": "server", "event": "carried", "server_id": "id-1", "to": "gone"}
    history = transitions.billing_history((facts, priced, carried, priced))
    assert history.resources == (r,)
    assert history.charges == (charge(r),)


def test_unknown_historical_server_without_billing_dimensions_stays_visible():
    lines = (
        {
            "entity": "server",
            "event": "transition",
            "provider": "aws",
            "pool": "spot",
            "server_id": "old",
            "server": "spot-1",
            "at": START.isoformat(),
            "to": "gone",
            "reading": {},
        },
    )
    history = transitions.billing_history(lines)
    assert history.issues
    assert "old" in " ".join(history.issues)


def test_carried_only_history_is_explicitly_incomplete():
    history = transitions.billing_history(({"entity": "server", "event": "carried", "server_id": "old", "to": "gone"},))
    assert any("carried-only" in problem for problem in history.issues)


def test_float_money_in_durable_evidence_is_refused():
    r = resource()
    row = transitions.billing_charge_line(charge(r))
    row["reading"]["amount"] = 0.1
    history = transitions.billing_history((transitions.billing_resource_line(r), row))
    assert not history.charges
    assert any("decimal string" in issue for issue in history.issues)


def test_exact_daemon_usage_supersedes_legacy_observation_interval():
    r = resource()
    old = {
        "entity": "run",
        "event": "transition",
        "server_id": r.server_id,
        "server": r.name,
        "wid": "wid",
        "run_id": "run",
    }
    history = transitions.billing_history(
        (
            transitions.billing_resource_line(r),
            {**old, "to": "live", "at": START.isoformat()},
            {**old, "to": "ended", "at": r.ended_at.isoformat()},
            transitions.billing_usage_line(use(r, "run", 0, 120)),
        )
    )
    assert len(history.usages) == 1
    assert history.usages[0].time_basis == "daemon"
    assert history.usages[0].project == "alpha"


def test_missing_resource_does_not_hide_known_money():
    done = costs.account((), (), (charge(resource()),))
    assert not done.complete
    assert done.totals == {"USD": Decimal("7.20")}
    assert done.rows[0].category == "unattributed"


def test_permanent_unknown_user_is_explicitly_unattributed():
    usage = Usage("permanent:example", "example", "wid", "run", START, START + timedelta(minutes=5), None, None)
    done = costs.account((), (usage,), ())
    assert not done.complete
    assert done.rows[0].seconds == 300
    assert done.totals == {}


@pytest.mark.parametrize("open_resource", [False, True])
def test_unpriced_server_preserves_known_run_time_project_and_separate_idle(open_resource):
    from dataclasses import replace

    r = resource()
    if open_resource:
        r = replace(r, ended_at=None)
    done = costs.account((r,), (use(r, "alice", 30, 90),), ())
    run = next(row for row in done.rows if row.run_id == "alice")
    assert run.project == "alpha"
    assert run.seconds == 3600
    assert run.status == "unpriced"
    assert run.amount is None
    assert any(row.category == "idle" and row.seconds >= 1800 for row in done.rows)
    assert done.totals == {}
