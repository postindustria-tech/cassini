"""Elapsed run time and machine allocation are independent of charge components."""

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from io import StringIO

import pytest
from rich.console import Console
from typer.testing import CliRunner

from cassini.fleet import cli, costs, render, transitions, wire
from cassini.fleet.billing import Charge
from tests.test_fleet_costs import START, charge, resource, use
from tests.test_fleet_costs_controller import source as source


def groups(report):
    return {(r["category"], r["key"]): r for r in wire.costs(report)["groups"]}


@pytest.mark.parametrize("priced", [False, True])
@pytest.mark.parametrize("permanent", [False, True])
def test_two_overlapping_runs_keep_elapsed_and_share_machine_time(priced, permanent):
    r = resource(hours=1)
    uses = (use(r, "alice", 0, 60), use(r, "bob", 0, 60))
    if permanent:
        uses = tuple(replace(u, resource_key="permanent:example", server="example") for u in uses)
    report = costs.account(() if permanent else (r,), uses, (charge(r, "1"),) if priced and not permanent else ())
    by_run = groups(report)
    for run in ("alice", "bob"):
        assert by_run["run", run]["elapsed_seconds"] == "3600"
        assert by_run["run", run]["allocated_machine_seconds"] == "1800"
        assert by_run["run", run]["amounts"] == ({"USD": "0.500000000000"} if priced and not permanent else {})
    assert report.totals == ({"USD": Decimal(1)} if priced and not permanent else {})


def test_rate_segments_and_storage_components_never_multiply_elapsed_or_allocation():
    r = resource(hours=1)
    middle = START + timedelta(minutes=30)
    charges = (
        Charge(r.key, "compute", START, middle, Decimal(".25"), "USD", "fixture", ()),
        Charge(r.key, "compute", middle, r.ended_at, Decimal(".75"), "USD", "fixture", ()),
        replace(charge(r, ".20"), component="root-storage"),
        replace(charge(r, ".10"), component="root-iops"),
    )
    report = costs.account((r,), (use(r, "alice", 0, 60), use(r, "bob", 0, 60)), charges)
    by_run = groups(report)
    assert report.totals == {"USD": Decimal("1.30")}
    for run in ("alice", "bob"):
        assert Decimal(by_run["run", run]["elapsed_seconds"]) == 3600
        assert Decimal(by_run["run", run]["allocated_machine_seconds"]) == 1800
        assert Decimal(by_run["run", run]["amounts"]["USD"]) == Decimal(".65")
    assert all("seconds" not in row for row in wire.costs(report)["rows"])


@pytest.mark.parametrize("by", ["run", "project", "day", "server"])
def test_different_run_ends_midnight_since_and_grouping_preserve_units(by):
    r = replace(resource(hours=3), started_at=START + timedelta(hours=23), ended_at=START + timedelta(hours=26))
    alice = replace(
        use(r, "alice", 0, 60), started_at=START + timedelta(hours=23, minutes=30), ended_at=START + timedelta(hours=25)
    )
    bob = replace(
        use(r, "bob", 0, 60),
        started_at=START + timedelta(hours=24),
        ended_at=START + timedelta(hours=26),
        project="beta",
    )
    report = costs.account((r,), (alice, bob), (charge(r, "3"),), since=START + timedelta(days=1), by=by)
    timing = wire.costs(report)
    assert report.totals == {"USD": Decimal("2")}
    rows = timing["time_rows"]
    assert {row["day"] for row in rows} == {"2026-11-26"}
    assert {row["run_id"]: Decimal(row["elapsed_seconds"]) for row in rows} == {"alice": 3600, "bob": 7200}
    assert {row["run_id"]: Decimal(row["allocated_machine_seconds"]) for row in rows} == {"alice": 1800, "bob": 5400}
    assert sum(Decimal(g["elapsed_seconds"]) for g in timing["groups"]) == 10800
    assert sum(Decimal(g["allocated_machine_seconds"]) for g in timing["groups"]) == 7200


def test_single_run_and_idle_have_one_canonical_time_projection():
    r = resource(hours=2)
    report = costs.account(
        (r,), (use(r, "alice", 30, 90),), (charge(r), replace(charge(r, "1"), component="root-storage"))
    )
    by_run = groups(report)
    assert by_run["run", "alice"]["elapsed_seconds"] == "3600"
    assert by_run["run", "alice"]["allocated_machine_seconds"] == "3600"
    assert by_run["idle", None]["elapsed_seconds"] == "3600"
    assert by_run["idle", None]["allocated_machine_seconds"] == "3600"
    assert report.totals == {"USD": Decimal("8.20")}


@pytest.mark.parametrize("permanent", [False, True])
def test_open_run_never_claims_imputed_resource_end_as_actual_elapsed(permanent):
    r = resource(hours=1)
    u = replace(use(r, "alice", 0, 60), ended_at=None)
    if permanent:
        u = replace(u, resource_key="permanent:example", server="example")
    report = costs.account(() if permanent else (r,), (u,), () if permanent else (charge(r, "1"),))
    row = groups(report)["run", "alice"]
    assert row["elapsed_seconds"] is None
    assert row["allocated_machine_seconds"] is None
    assert row["time_status"] == "incomplete"
    if not permanent:
        assert report.totals == {"USD": Decimal(1)}


def test_render_names_both_seconds_units_and_uses_accounting_values():
    r = resource(hours=1)
    report = costs.account((r,), (use(r, "alice", 0, 60), use(r, "bob", 0, 60)), (charge(r, "1"),))
    out = StringIO()
    console = Console(file=out, width=180, color_system=None)
    for item in render.costs(report).out:
        console.print(item)
    shown = out.getvalue()
    assert "Elapsed (s)" in shown
    assert "Allocated machine (s)" in shown
    assert "3600" in shown and "1800" in shown
    assert "0.50 USD" in shown


def test_seven_concurrent_runs_conserve_allocated_machine_seconds_exactly():
    r = resource(hours=1)
    report = costs.account((r,), tuple(use(r, str(n), 0, 60) for n in range(7)), (charge(r, "1"),))
    timed = wire.costs(report)["groups"]
    assert sum(Decimal(row["allocated_machine_seconds"]) for row in timed) == Decimal(3600)
    assert sum(Decimal(row["elapsed_seconds"]) for row in timed) == Decimal(25200)
    assert report.totals == {"USD": Decimal(1)}


def test_grouped_currencies_and_statuses_share_one_timing_projection():
    a, b = resource(hours=1), resource("hetzner", hours=1)
    charges = (
        charge(a, "1"),
        charge(b, "2", "EUR"),
        replace(charge(a), amount=None, error="unknown root rate", component="root-storage"),
    )
    report = costs.account((a, b), (use(a, "alice", 0, 60), use(b, "bob", 0, 60)), charges, by="project")
    row = groups(report)["run", "alpha"]
    assert row["elapsed_seconds"] == "7200"
    assert row["allocated_machine_seconds"] == "7200"
    assert {k: Decimal(v) for k, v in row["amounts"].items()} == {"USD": 1, "EUR": 2}
    assert "unpriced" in row["statuses"]
    assert not report.complete


def test_unfiltered_midnight_and_partial_since_clip_actual_run_interval():
    r = replace(resource(), started_at=START + timedelta(hours=23), ended_at=START + timedelta(hours=25))
    run = replace(
        use(r, "alice", 0, 60),
        started_at=START + timedelta(hours=23, minutes=30),
        ended_at=START + timedelta(hours=24, minutes=30),
    )
    whole = costs.account((r,), (run,), (charge(r, "2"),))
    actual = [row for row in wire.costs(whole)["time_rows"] if row["run_id"] == "alice"]
    assert [(row["day"], row["elapsed_seconds"]) for row in actual] == [("2026-11-25", "1800"), ("2026-11-26", "1800")]
    filtered = costs.account((r,), (run,), (charge(r, "2"),), since=START + timedelta(hours=24, minutes=15))
    timed = groups(filtered)["run", "alice"]
    assert timed["elapsed_seconds"] == "900"
    assert timed["allocated_machine_seconds"] == "900"
    assert filtered.totals == {"USD": Decimal(".75")}


def test_open_resource_keeps_known_finished_run_time_and_unknown_remaining_lifetime():
    r = replace(resource(hours=1), ended_at=None)
    report = costs.account((r,), (use(r, "alice", 0, 60),), ())
    timed = groups(report)
    assert timed["run", "alice"]["elapsed_seconds"] == "3600"
    assert timed["run", "alice"]["allocated_machine_seconds"] == "3600"
    assert timed["unattributed", None]["elapsed_seconds"] is None
    assert timed["unattributed", None]["allocated_machine_seconds"] is None
    assert not report.complete


def test_run_finished_clock_is_not_clipped_to_earlier_resource_end():
    r = resource(hours=1)
    run = use(r, "alice", 0, 120)
    report = costs.account((r,), (run,), (charge(r, "1"),))
    timed = groups(report)["run", "alice"]
    assert timed["elapsed_seconds"] == "7200"
    assert timed["allocated_machine_seconds"] is None
    assert timed["time_status"] == "incomplete"
    assert report.totals == {"USD": Decimal(1)}


def test_closed_run_elapsed_remains_known_when_overlapping_an_unknown_end():
    r = resource(hours=1)
    uses = (use(r, "alice", 0, 60), replace(use(r, "bob", 30, 60), ended_at=None))
    report = costs.account((r,), uses, (charge(r, "1"),))
    timed = groups(report)
    assert timed["run", "alice"]["elapsed_seconds"] == "3600"
    assert timed["run", "alice"]["allocated_machine_seconds"] is None
    assert timed["run", "bob"]["elapsed_seconds"] is None
    assert report.totals == {"USD": Decimal(1)}


def test_builder_clock_is_machine_time_but_image_storage_is_not():
    builder = replace(resource(hours=1), kind="builder")
    image = replace(resource(hours=1), kind="image")
    report = costs.account(
        (builder, image), (), (charge(builder, "1"), replace(charge(image, ".10"), component="image-storage"))
    )
    timed = groups(report)
    assert timed["bake", None]["elapsed_seconds"] == "3600"
    assert timed["bake", None]["allocated_machine_seconds"] == "3600"
    assert timed["bake-storage", None]["elapsed_seconds"] is None
    assert timed["bake-storage", None]["allocated_machine_seconds"] is None
    assert report.totals == {"USD": Decimal("1.10")}


def test_actual_controller_cli_exposes_elapsed_and_machine_share_once(source):
    path, calls = source
    r = resource(hours=1)
    records = [
        transitions.billing_resource_line(r),
        transitions.billing_charge_line(charge(r, "1")),
        transitions.billing_usage_line(use(r, "alice", 0, 60)),
        transitions.billing_usage_line(use(r, "bob", 0, 60)),
    ]
    path.write_text("\n".join(json.dumps(row) for row in records) + "\n")
    result = CliRunner().invoke(cli.app, ["costs", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert len(calls) == 1
    assert len(data["time_rows"]) == 2
    for row in data["groups"]:
        assert row["elapsed_seconds"] == "3600"
        assert row["allocated_machine_seconds"] == "1800"
        assert Decimal(row["amounts"]["USD"]) == Decimal(".50")
    assert data["totals"] == {"USD": "1.000000000000"}


@pytest.mark.parametrize("basis", ["daemon", "observed"])
def test_positively_known_zero_length_run_is_zero_not_unknown(basis):
    r = resource(hours=1)
    u = replace(use(r, "zero", 30, 30), time_basis=basis)
    timed = groups(costs.account((r,), (u,), (charge(r, "1"),)))["run", "zero"]
    assert timed["elapsed_seconds"] == "0"
    assert timed["allocated_machine_seconds"] == "0"
    assert timed["time_status"] == ("known" if basis == "daemon" else "observed")


def test_actual_cli_late_open_run_stays_pending_without_negative_end_imputation(source):
    path, _ = source
    r = resource(hours=1)
    late = replace(use(r, "late", 120, 180), ended_at=None)
    records = [
        transitions.billing_resource_line(r),
        transitions.billing_charge_line(charge(r, "1")),
        transitions.billing_usage_line(late),
    ]
    path.write_text("\n".join(json.dumps(row) for row in records) + "\n")
    result = CliRunner().invoke(cli.app, ["costs", "--json"])
    assert result.exit_code == 1, result.output
    data = json.loads(result.stdout)
    assert data["totals"] == {"USD": "1"}
    assert data["complete"] is False
    pending = next(row for row in data["groups"] if row["key"] == "late")
    assert pending["elapsed_seconds"] is None
    assert pending["allocated_machine_seconds"] is None
    assert pending["time_status"] == "incomplete"
