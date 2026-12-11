"""Whole-fleet dashboard: native records, honest money, bounded polling."""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from textual.widgets import DataTable, Static, TabbedContent
from typer.testing import CliRunner

from cassini import main, stats_app
from cassini.fleet import dashboard
from cassini.fleet.billing import CostRow, Report
from cassini.fleet.domain import ObservedSlot, SlotPhase
from tests.fleet_world import pool, server, top_once
from tests.test_stats_app import run_settled

NOW = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)


def report(*, unknown: bool = True) -> Report:
    rows = [
        CostRow(
            "run",
            "worker",
            "aws/worker",
            "run-1",
            "project",
            None,
            "2026-12-08",
            Decimal(60),
            Decimal("1.25"),
            "USD",
            "estimated",
        )
    ]
    if unknown:
        rows.append(
            CostRow("idle", "worker", "aws/worker", None, None, None, "2026-12-08", Decimal(20), None, None, "unpriced")
        )
    return Report(tuple(rows), {"USD": Decimal("1.25")}, by="server")


def test_loader_includes_provider_builders_without_inferring_from_open_bill(tmp_path, monkeypatch):
    cfg = tmp_path / "fleet.toml"
    cfg.write_text('[[machine]]\nname="permanent"\nmax_runs=1\n' + pool())
    world = tmp_path / "world.json"
    world.write_text(
        json.dumps(
            {
                "servers": [
                    server("1", "worker"),
                    server("2", "builder", fleet="builder"),
                ],
                "machines": {
                    "permanent": {"top_once": top_once()},
                    "fleet-worker": {"top_once": top_once(("run", "testing", "sa-dashboard-live"))},
                },
            }
        )
    )
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))
    monkeypatch.setenv("CASSINI_FLEET_FAKE", str(world))
    monkeypatch.setenv("CASSINI_FLEET_SSH_CONFIG", str(tmp_path / "ssh.conf"))
    retired = replace(report().rows[-1], category="bake", server="retired-builder", resource_key="old/builder")
    monkeypatch.setattr(dashboard.costs, "report", lambda **kw: replace(report(), rows=(*report().rows, retired)))
    snapshot = dashboard.read_snapshot()
    assert snapshot.fleet is not None
    assert {v.machine.name for v in snapshot.fleet.machines} == {"permanent", "worker"}
    assert [b.server.name for b in snapshot.builders] == ["builder"]
    worker = next(view for view in snapshot.fleet.machines if view.machine.name == "worker")
    assert worker.observation.complete
    assert any(
        row[0] == "worker" and row[1] == "sa-dashboard-live" and row[3] == "testing"
        for row in dashboard.run_rows(snapshot)
    )
    assert snapshot.costs is not None and snapshot.costs.totals == {"USD": Decimal("1.25")}
    assert any(row[0] == "retired-builder" for row in dashboard.cost_rows(snapshot.costs))
    assert "retired-builder" not in {row[0] for row in dashboard.machine_rows(snapshot)}

    view = snapshot.fleet.machines[0]
    reserved = replace(view.observation, slots=(ObservedSlot(0, SlotPhase.RESERVED, "preparing-run", "run"),))
    fleet = replace(snapshot.fleet, machines=(replace(view, observation=reserved),))
    runs = dashboard.run_rows(replace(snapshot, fleet=fleet))
    assert any(row[1] == "preparing-run" and row[3] == "reserved" for row in runs)


def test_inventory_failure_does_not_hide_money_or_claim_no_builders(monkeypatch):
    def failed(*args, **kwargs):
        raise OSError("provider unavailable")

    ctx = SimpleNamespace(config=SimpleNamespace(pools=[SimpleNamespace(name="spot")]), providers=failed)
    monkeypatch.setattr(dashboard.context, "build", lambda: ctx)
    monkeypatch.setattr(dashboard.service, "status", failed)
    monkeypatch.setattr(dashboard.costs, "report", lambda **kw: report())
    snapshot = dashboard.read_snapshot()
    assert snapshot.fleet is None
    assert any("Builders in spot unavailable" in error for error in snapshot.errors)
    assert any("Fleet inventory unavailable" in error for error in snapshot.errors)
    assert snapshot.costs is not None and "USD 1.25" in dashboard.cost_summary(snapshot.costs)


def test_native_money_keeps_partial_coverage_and_never_zeros_unknown():
    rows = dashboard.cost_rows(report())
    assert any("USD 1.25" in row[2] for row in rows)
    assert any("unpriced" in row[3] for row in rows)
    summary = dashboard.cost_summary(report())
    assert "USD 1.25" in summary and "incomplete" in summary.lower()
    assert "unpriced" in summary.lower()
    assert "USD 0" not in summary


def test_no_priced_charges_says_unknown_not_zero():
    unknown = replace(report(), rows=(report().rows[-1],), totals={})
    text = dashboard.cost_summary(unknown)
    assert "no priced charges" in text.lower()
    assert "unknown" in text.lower()
    assert "0.00" not in text


@pytest.mark.asyncio
async def test_dashboard_defaults_and_navigation_and_prices():
    snapshot = dashboard.Snapshot(NOW, None, (), report(), ("worker inventory unavailable",))
    app = dashboard.FleetDashboard(read=lambda: snapshot)
    assert app.interval == 300
    async with run_settled(app, size=(110, 35)) as pilot:
        await app._poll.wait()
        await pilot.pause()
        assert "USD 1.25" in str(app.query_one("#cost-summary", Static).render())
        assert app.query_one("#costs", DataTable).row_count == 2
        assert "worker inventory unavailable" in str(app.query_one("#health", Static).render())
        await pilot.press("3")
        assert app.query_one(TabbedContent).active == "costs-pane"
        await pilot.press("q")


@pytest.mark.asyncio
async def test_refreshes_do_not_overlap_or_cancel_a_slow_read():
    entered, release = threading.Event(), threading.Event()
    count = 0

    def read():
        nonlocal count
        count += 1
        if count == 2:
            entered.set()
            assert release.wait(5)
        return dashboard.Snapshot(NOW, None, (), report(), ())

    app = dashboard.FleetDashboard(read=read)
    async with app.run_test(size=(100, 30)):
        await app._poll.wait()
        second = app.refresh_snapshot()
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            assert app.refresh_snapshot() is second
            assert app.refresh_snapshot() is second
            assert count == 2
        finally:
            release.set()
            await second.wait()
        assert count == 2


@pytest.mark.asyncio
async def test_a_failed_refresh_marks_previous_success_stale():
    count = 0

    def read():
        nonlocal count
        count += 1
        if count > 1:
            raise OSError("controller unavailable")
        return dashboard.Snapshot(NOW, None, (), report(), ())

    app = dashboard.FleetDashboard(read=read)
    async with run_settled(app, size=(100, 30)):
        await app._poll.wait()
        await app.refresh_snapshot().wait()
        assert "STALE" in str(app.query_one("#health", Static).render())
        assert "controller unavailable" in str(app.query_one("#health", Static).render())
        assert app.query_one("#costs", DataTable).row_count == 2


def test_cli_exposes_five_minute_default_and_passes_since(monkeypatch):
    got = []
    monkeypatch.setattr(dashboard, "run", lambda **kw: got.append(kw))
    result = CliRunner().invoke(main.app, ["fleet", "dashboard", "--since", "2026-12-01"])
    assert result.exit_code == 0, result.output
    assert got == [{"interval": 300.0, "since": "2026-12-01"}]


def test_noninteractive_command_refuses_before_polling(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("a noninteractive invocation must not poll or start the TUI")

    monkeypatch.setattr(dashboard, "read_snapshot", forbidden)
    monkeypatch.setattr(dashboard.FleetDashboard, "run", forbidden)
    result = CliRunner().invoke(main.app, ["fleet", "dashboard"])
    assert result.exit_code == 2
    assert "interactive terminal" in result.output


def test_invalid_date_refuses_before_polling(monkeypatch):
    monkeypatch.setattr(dashboard.FleetDashboard, "run", lambda *a, **kw: pytest.fail("invalid date reached TUI"))
    result = CliRunner().invoke(main.app, ["fleet", "dashboard", "--since", "2026-99-99"])
    assert result.exit_code == 2
    assert "YYYY-MM-DD" in result.output


def test_terminal_capture_clears_an_earlier_tty_if_no_longer_valid(monkeypatch):
    monkeypatch.setattr(stats_app, "_original_termios", ["old tty"])
    monkeypatch.setattr(stats_app.sys.stdout, "fileno", lambda: 1)

    def not_tty(fd):
        raise stats_app.termios.error("not a tty")

    monkeypatch.setattr(stats_app.termios, "tcgetattr", not_tty)
    stats_app.capture_terminal()
    assert stats_app._original_termios is None
