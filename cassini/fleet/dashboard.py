"""Whole-fleet terminal view over native inventory and durable accounting.

Five-minute reads never request provider prices or perform fleet actions.
A builder's presence comes from its provider, never from an open billing row.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import DataTable, Footer, Header, Static, TabbedContent, TabPane
from textual.worker import Worker

from cassini import stats_app
from cassini.fleet import context, costs, service, wire
from cassini.fleet.billing import Report
from cassini.fleet.domain import CloudServer, FleetValue, Selector
from cassini.fleet.inventory import FleetStatus, Listing
from cassini.fleet.outcome import describe

DEFAULT_INTERVAL_S = 300.0


@dataclass(frozen=True)
class ListedBuilder:
    pool: str
    server: CloudServer


@dataclass(frozen=True)
class Snapshot:
    read_at: datetime
    fleet: FleetStatus | None
    builders: tuple[ListedBuilder, ...]
    costs: Report | None
    errors: tuple[str, ...]


def read_snapshot(*, since: str | None = None) -> Snapshot:
    """One read of each source; a failed pool is unknown, never empty."""
    errors: list[str] = []
    fleet = None
    builders: list[ListedBuilder] = []
    report = None
    ctx = context.build()

    def aliases(listed: Listing) -> None:
        errors.extend(service.write_ssh_report(listed, hint=False))

    try:
        fleet = service.status(context=ctx, on_listed=aliases)
        errors.extend(f"Workers in {name}: {why}" for name, why in fleet.pool_errors.items())
    except Exception as exc:  # noqa: BLE001 -- one failed read must not erase the other source
        errors.append(f"Fleet inventory unavailable: {describe(exc)}")
    for pool in ctx.config.pools:
        try:
            listed = ctx.providers(pool).list_servers(Selector.of(FleetValue.BUILDER, pool.name))
            builders.extend(ListedBuilder(pool.name, s) for s in listed if not s.gone)
        except Exception as exc:  # noqa: BLE001 -- do not present a failed pool as zero builders
            errors.append(f"Builders in {pool.name} unavailable: {describe(exc)}")
    try:
        report = costs.report(since=since, by="server")
    except Exception as exc:  # noqa: BLE001 -- keep usable inventory when accounting cannot be read
        errors.append(f"Accounting unavailable: {describe(exc)}")
    return Snapshot(datetime.now(timezone.utc), fleet, tuple(builders), report, tuple(errors))


def _amounts(values: dict) -> str:
    return " · ".join(f"{currency} {amount}" for currency, amount in sorted(values.items()))


def cost_summary(report: Report | None) -> str:
    if report is None:
        return "Costs unavailable; amounts unknown"
    amounts = _amounts({currency: str(amount) for currency, amount in report.totals.items()})
    unknown = {row.resource_key for row in report.rows if row.amount is None and row.status != "time-only"}
    priced = {row.resource_key for row in report.rows if row.amount is not None}
    state = "complete" if report.complete else "incomplete"
    money = f"Known totals: {amounts}" if amounts else "No priced charges; amounts unknown"
    return f"{money}  |  Accounting {state} · {len(priced)} priced / {len(unknown)} unpriced or partial resources"


def cost_rows(report: Report | None) -> list[tuple[str, str, str, str]]:
    if report is None:
        return []
    return [
        (
            str(group["key"] or "unattributed"),
            str(group["category"]),
            _amounts(group["amounts"]) or ("time only" if group["statuses"] == ["time-only"] else "unknown"),
            ", ".join(group["statuses"]),
        )
        for group in wire.costs(report)["groups"]
    ]


def machine_rows(snapshot: Snapshot) -> list[tuple[str, ...]]:
    rows: list[tuple[str, ...]] = []
    if snapshot.fleet is not None:
        for view in snapshot.fleet.machines:
            m, observation = view.machine, view.observation
            complete = observation.complete
            rows.append(
                (
                    m.name,
                    "permanent" if m.server is None else "worker",
                    m.pool or "—",
                    view.state.value,
                    f"{view.full_runs}/{m.max_runs}" if complete else "unknown",
                    str(view.free_slots) if complete else "unknown",
                    f"{observation.load1:g}/{observation.cores}" if complete else "unknown",
                    f"{observation.mem_available_gb:g}/{observation.mem_total_gb:g} GB"
                    if complete and observation.mem_available_gb is not None
                    else "unknown",
                    observation.error or "",
                )
            )
    rows.extend(
        (
            b.server.name,
            "builder",
            b.pool,
            b.server.status,
            "not a run worker",
            "—",
            "not probed",
            "not probed",
            f"{b.server.server_type} · {b.server.location}",
        )
        for b in snapshot.builders
    )
    return rows


def run_rows(snapshot: Snapshot) -> list[tuple[str, ...]]:
    rows: list[tuple[str, ...]] = []
    if snapshot.fleet is None:
        return rows
    for view in snapshot.fleet.machines:
        seen: set[str] = set()
        for run in view.live_runs:
            identity = run.run_id or run.id
            seen.add(identity)
            rows.append((view.machine.name, identity, run.kind or "unknown", run.phase, run.project or "unknown"))
        for slot in view.observation.taken_slots:
            if slot.run_id is not None and slot.run_id in seen:
                continue
            rows.append(
                (
                    view.machine.name,
                    slot.run_id or "unknown",
                    slot.kind or "unknown",
                    slot.phase.value,
                    slot.why or "slot reserved/held; supervisor may not have started",
                )
            )
    return rows


class FleetDashboard(App[None]):
    """A read-only UI; timer and manual refresh share one in-flight worker."""

    TITLE = "Cassini fleet"
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("r", "refresh_snapshot", "Refresh"),
        Binding("1", "fleet_tab", "Fleet"),
        Binding("2", "runs_tab", "Runs"),
        Binding("3", "costs_tab", "Costs"),
    ]
    CSS = """
    #read-status, #fleet-summary, #cost-summary { height: auto; padding: 0 1; }
    #health { height: auto; max-height: 4; color: $warning; padding: 0 1; }
    TabbedContent { height: 1fr; }
    DataTable { height: 1fr; }
    #cost-basis, #cost-issues { height: auto; max-height: 5; padding: 0 1; }
    """

    def __init__(
        self,
        *,
        interval: float = DEFAULT_INTERVAL_S,
        since: str | None = None,
        read: Callable[[], Snapshot] | None = None,
    ) -> None:
        super().__init__()
        if interval <= 0:
            raise ValueError("refresh interval must be positive")
        self.interval = interval
        self.since = since
        self._read = read or (lambda: read_snapshot(since=since))
        self._poll: Worker[None] | None = None
        self._last: Snapshot | None = None

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static("Reading fleet…", id="read-status", markup=False)
        yield Static(id="fleet-summary", markup=False)
        yield Static("Costs not read yet", id="cost-summary", markup=False)
        yield Static(id="health", markup=False)
        with TabbedContent(initial="fleet-pane"):
            with TabPane("Fleet", id="fleet-pane"):
                yield DataTable(id="machines", zebra_stripes=True)
            with TabPane("Runs", id="runs-pane"):
                yield DataTable(id="runs", zebra_stripes=True)
            with TabPane("Costs", id="costs-pane"):
                yield Static(
                    "Net catalogue estimates; not an invoice. In-flight and missing amounts are not zero.",
                    id="cost-basis",
                    markup=False,
                )
                yield DataTable(id="costs", zebra_stripes=True)
                yield Static(id="cost-issues", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self.refresh_snapshot()
        self.set_interval(self.interval, self.refresh_snapshot)
        if not self.is_headless:
            # Share stats' mitigation for Textual's known SIGCONT thread leak.
            # Driver setup must happen before this handler is installed.
            stats_app.install_sigcont_watchdog()

    def refresh_snapshot(self) -> Worker[None]:
        if self._poll is not None and not self._poll.is_finished:
            return self._poll
        self._poll = self.run_worker(self._poll_and_render, thread=True, group="fleet-poll")
        return self._poll

    def action_refresh_snapshot(self) -> None:
        self.refresh_snapshot()

    def action_fleet_tab(self) -> None:
        self.query_one(TabbedContent).active = "fleet-pane"

    def action_runs_tab(self) -> None:
        self.query_one(TabbedContent).active = "runs-pane"

    def action_costs_tab(self) -> None:
        self.query_one(TabbedContent).active = "costs-pane"

    def _poll_and_render(self) -> None:
        try:
            snapshot = self._read()
        except Exception as exc:  # noqa: BLE001 -- errors stay visible while the next refresh remains possible
            self.call_from_thread(self._failed, describe(exc))
            return
        self.call_from_thread(self._render_snapshot, snapshot)

    def _failed(self, why: str) -> None:
        previous = self._last.read_at.isoformat() if self._last else "none"
        self.query_one("#health", Static).update(f"STALE — refresh failed: {why}. Last successful read: {previous}")

    def _table(self, selector: str, columns: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> None:
        table = self.query_one(selector, DataTable)
        selected = table.cursor_row
        table.clear(columns=True)
        table.add_columns(*columns)
        for row in rows:
            table.add_row(*(Text(cell) for cell in row))
        if rows:
            table.move_cursor(row=min(selected, len(rows) - 1))

    def _render_snapshot(self, snapshot: Snapshot) -> None:
        self._last = snapshot
        scope = f"since {self.since} UTC" if self.since else "all retained accounting history"
        self.query_one("#read-status", Static).update(
            f"Read {snapshot.read_at:%Y-%m-%d %H:%M:%S UTC} · refresh every {self.interval:g}s · costs: {scope}"
        )
        fleet = snapshot.fleet
        self.query_one("#fleet-summary", Static).update(
            f"Known inventory: {len(fleet.machines)} workers/permanent · {len(snapshot.builders)} builders observed · "
            f"{fleet.full_runs} full runs live/starting · {fleet.free_slots} known free slots"
            if fleet is not None
            else f"Worker inventory unavailable · {len(snapshot.builders)} builders observed"
        )
        self.query_one("#cost-summary", Static).update(cost_summary(snapshot.costs))
        self.query_one("#health", Static).update("\n".join(snapshot.errors))
        self._table(
            "#machines",
            ("Machine", "Role", "Pool", "State", "Runs", "Free", "Load/cores", "Memory available", "Note"),
            machine_rows(snapshot),
        )
        self._table("#runs", ("Machine", "Run", "Kind", "Phase", "Project / reservation"), run_rows(snapshot))
        self._table("#costs", ("Machine", "Category", "Known charges", "Coverage/status"), cost_rows(snapshot.costs))
        issues = snapshot.costs.issues if snapshot.costs is not None else ()
        lines = list(issues[:3])
        if len(issues) > 3:
            lines.append(f"{len(issues) - 3} more accounting issues; cassini fleet costs --json shows all details")
        self.query_one("#cost-issues", Static).update("\n".join(lines))


def run(*, interval: float = DEFAULT_INTERVAL_S, since: str | None = None) -> None:
    if since is not None:
        try:
            parsed = datetime.strptime(since, "%Y-%m-%d")
            if parsed.date().isoformat() != since:
                raise ValueError
        except ValueError:
            raise ValueError("--since must be an ISO date YYYY-MM-DD (UTC)") from None
    if not (sys.stdout.isatty() and sys.stdin.isatty()):
        raise ValueError("dashboard requires an interactive terminal; use cassini fleet status and cassini fleet costs")
    stats_app.capture_terminal()
    FleetDashboard(interval=interval, since=since).run()
