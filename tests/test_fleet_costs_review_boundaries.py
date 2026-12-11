"""Independent-review counterexamples, verified through real local boundaries."""

import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from cassini import initiator, labels, lifecycle, main, model, profile, runtime, top
from cassini import launch as launch_mod
from cassini.fleet import billing_service, context, costs, domain, journal_history, transitions
from cassini.fleet import journal as journal_mod
from cassini.fleet.billing import MAX_CHARGES, MAX_ENVELOPE_BYTES, Charge, Usage, merge_dimensions, validate_charges
from cassini.fleet.journal import JsonlJournal
from cassini.fleet.pricing_transport import LocalPricing
from tests.fleet_world import IDLE
from tests.test_fleet_billing_settlement import setup
from tests.test_fleet_costs import START, resource
from tests.test_fleet_routing import PERMANENT
from tests.test_fleet_routing import world as world


@pytest.mark.parametrize("mapping", ["valid", "missing", "mismatch"])
def test_finished_supervisor_real_top_parse_journal_account_roundtrip(tmp_path, monkeypatch, mapping):
    end = START + timedelta(minutes=5)
    monkeypatch.setattr(lifecycle, "runtime_docker_socket", lambda: "/run/user/1000/docker.sock")
    spec = lifecycle.supervisor_spec(
        wid="sa-12345678",
        worktree="salesagent",
        branch="main",
        run_id="a" * 32,
        base="/srv",
        workdir="/srv/sa-runs/sa-12345678",
        suites=("bdd",),
        command=["true"],
        max_parallel=1,
        forward={},
        kind=labels.Kind.RUN,
        box=None,
        required_services=(),
        provisioning_services=(),
        daemon_name="fixture",
        image="sha256:" + "1" * 64,
        machine_max_runs=1,
        idle_timeout_minutes=10,
        project="alpha",
        billing_identity="alice@example.test",
    )
    stamped = dict(spec.labels)
    if mapping == "missing":
        stamped.pop(labels.CANONICAL_IDENTITY)
    if mapping == "mismatch":
        stamped[labels.CANONICAL_IDENTITY] = "bob@example.test"
    attrs = {
        "Id": "1" * 64,
        "Name": "/" + spec.name,
        "State": {"Running": False, "StartedAt": START.isoformat(), "FinishedAt": end.isoformat(), "ExitCode": 0},
        "Config": {"Labels": stamped},
    }
    run = model.RunState(
        observed_at=model.DaemonTime(info={"SystemTime": end.isoformat()}), containers=(model.Observation(attrs),)
    )
    assert run.started_at is None  # existing work-elapsed meaning is preserved
    status = model.PollStatus(
        reachable=model.Reading.YES,
        poll_complete=model.Reading.YES,
        container_census=1,
        observed_at=run.observed_at,
        runs={str(model.RunKey("sa-12345678", "a" * 32)): run},
    )
    observed = domain.parse_top_once(top.as_json(top.HostStats(8, 0, 0, 16, 1, None), status))
    assert observed.runs[0].started_at == START
    ctx, fleet = setup(tmp_path, lambda _: pytest.fail("permanent usage has no provider"))
    ctx.journal.path.write_text("")
    machine = domain.Machine("example", domain.Kind.PERMANENT, "example", 1)
    view = domain.assess(machine, observed, now=end)
    assert billing_service.settle(ctx, replace(fleet, machines=(view,), observed_at=end)) == ()
    history = transitions.billing_history(ctx.journal.history())
    report = costs.account(history.resources, history.usages, history.charges, issues=history.issues)
    assert len(history.usages) == 1
    assert report.rows[0].seconds == 300
    assert report.rows[0].project == "alpha"
    assert report.rows[0].amount is None
    assert report.complete is (mapping == "valid")
    if mapping != "valid":
        assert report.rows[0].initiator is None
        assert any("canonical identity" in issue for issue in report.issues)


@pytest.mark.parametrize("rotated", [False, True])
def test_actual_reader_refuses_current_or_rotated_fifo_without_hanging(tmp_path, rotated):
    current = tmp_path / "fleet-journal.jsonl"
    path = current
    if rotated:
        current.write_text("{}\n")
        path = tmp_path / "fleet-journal.20261125T000000Z-2.jsonl"
    os.mkfifo(path)
    code = (
        "import sys;from pathlib import Path;"
        "from cassini.fleet.journal_history import read_history;read_history(Path(sys.argv[1]))"
    )
    done = subprocess.run([sys.executable, "-c", code, str(current)], capture_output=True, text=True, timeout=1)
    assert done.returncode != 0
    assert "regular file" in done.stderr


def test_partial_legacy_charge_is_incomplete_then_repaired_by_one_envelope(tmp_path):
    r = resource()
    middle = START + timedelta(hours=1)
    first = Charge(r.key, "compute", START, middle, Decimal(1), "USD", "fixture", ())
    second = Charge(r.key, "compute", middle, r.ended_at, Decimal(1), "USD", "fixture", ())
    calls = []

    def price(given):
        calls.append(given)
        return first, second

    ctx, fleet = setup(tmp_path, price)
    ctx.journal.append([transitions.billing_resource_line(r), transitions.billing_charge_line(first)])
    history = transitions.billing_history(ctx.journal.history())
    assert not costs.account(history.resources, (), history.charges).complete
    assert billing_service.settle(ctx, fleet) == ()
    assert billing_service.settle(ctx, fleet) == ()
    history = transitions.billing_history(ctx.journal.history())
    assert len(calls) == 1
    assert r.key in history.complete_sets
    assert len(history.charges) == 2
    assert costs.account(history.resources, (), history.charges).totals == {"USD": 2}
    assert sum(row.get("event") == "priced-set" for row in ctx.journal.history()) == 1


def test_torn_envelope_never_publishes_half_success_and_retries(tmp_path):
    r = resource()
    middle = START + timedelta(hours=1)
    charges = (
        Charge(r.key, "compute", START, middle, Decimal(1), "USD", "fixture", ()),
        Charge(r.key, "compute", middle, r.ended_at, Decimal(1), "USD", "fixture", ()),
    )
    calls = []
    ctx, fleet = setup(tmp_path, lambda given: calls.append(given) or charges)

    class TornOnce(JsonlJournal):
        failed = False

        def append(self, lines):
            rows = tuple(lines)
            if not self.failed and any(row.get("event") == "priced-set" for row in rows):
                self.failed = True
                encoded = json.dumps(rows[0]).encode()
                with self.path.open("ab") as handle:
                    handle.write(encoded[: len(encoded) // 2])
                raise OSError("fixture crash halfway through whole envelope")
            return super().append(rows)

    ctx.journal = TornOnce(ctx.journal.path)
    ctx.journal.append([transitions.billing_resource_line(r)])
    assert billing_service.settle(ctx, fleet)
    first = transitions.billing_history(ctx.journal.history())
    assert not first.charges and not first.complete_sets
    assert not costs.account(first.resources, (), first.charges).complete
    assert billing_service.settle(ctx, fleet) == ()
    recovered = transitions.billing_history(ctx.journal.history())
    assert len(calls) == 2
    assert len(recovered.charges) == 2
    assert r.key in recovered.complete_sets
    assert costs.account(recovered.resources, (), recovered.charges).totals == {"USD": 2}
    assert ctx.journal.skipped > 0  # audit damage stays explicitly visible


def test_invalid_usage_isolated_and_valid_later_run_still_recorded(tmp_path):
    ctx, fleet = setup(tmp_path, lambda _: ())
    ctx.journal.path.write_text("")
    invalid = domain.ObservedRun(
        "bad-wid", "run", "idle", run_id="bad", started_at=START + timedelta(seconds=1), finished_at=START
    )
    valid = domain.ObservedRun(
        "good-wid", "run", "idle", run_id="good", started_at=START, finished_at=START + timedelta(minutes=5)
    )
    machine = domain.Machine("example", domain.Kind.PERMANENT, "example", 2)
    view = domain.assess(machine, domain.Observation(True, (invalid, valid)), now=fleet.observed_at)
    errors = billing_service.settle(ctx, replace(fleet, machines=(view,)))
    assert any("invalid billing usage" in error for error in errors)
    history = transitions.billing_history(ctx.journal.history())
    assert [use.run_id for use in history.usages] == ["good"]
    assert any("invalid daemon interval" in issue for issue in history.issues)


def test_orphan_charge_since_and_day_filter_preserves_only_visible_money():
    from decimal import Decimal

    r = resource(hours=48)
    c = Charge(r.key, "compute", START, r.ended_at, Decimal(48), "USD", "fixture", ())
    done = costs.account((), (), (c,), since=START + timedelta(days=1), by="day")
    assert not done.complete
    assert done.totals == {"USD": 24}
    assert {row.day for row in done.rows} == {"2026-11-26"}


@pytest.mark.parametrize("arguments", [("run", "--detach"), ("test", "unit"), ("start-run", "--suite", "unit", "true")])
def test_all_actual_launch_entrypoints_forward_profile_and_billing_identity(world, monkeypatch, tmp_path, arguments):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    prof = profile.Profile(
        name="alpha",
        compose_file="docker-compose.yml",
        service="tests",
        run_command=("true",),
        mem_gb=65.0,
        suites={"unit": "tests/unit"},
    )
    monkeypatch.setattr(main.profile, "load", lambda _: prof)
    world.write('billing_identity="alice@example.test"\n' + PERMANENT, {"worker-a-vm": IDLE})
    calls = []

    def started(*args, **kwargs):
        calls.append(kwargs)
        return "fixture-supervisor"

    monkeypatch.setattr(launch_mod, "start_run", started)
    result = world.invoke(*arguments)
    assert calls, result.output
    assert calls[0]["project"] == "alpha"
    assert calls[0]["billing_identity"] == "alice@example.test"


def test_charge_count_and_serialized_bytes_are_bounded_before_publication(tmp_path):
    r = resource()
    c = Charge(r.key, "compute", START, r.ended_at, Decimal(1), "USD", "fixture", ())
    with pytest.raises(ValueError, match="bounded"):
        validate_charges(r, (c,) * (MAX_CHARGES + 1))
    assert journal_history.MAX_RECORD_BYTES == MAX_ENVELOPE_BYTES
    journal = JsonlJournal(tmp_path / "journal.jsonl")
    journal.path.write_text("")
    oversized = replace(c, provenance="x" * MAX_ENVELOPE_BYTES)
    with pytest.raises(OSError, match="4MiB"):
        journal.append_billing_set(transitions.billing_charge_set_line(r, (oversized,)))
    assert journal.path.read_bytes() == b""


def test_parseable_partial_envelope_is_not_complete():
    r = resource()
    c = Charge(r.key, "compute", START, START + timedelta(hours=1), Decimal(1), "USD", "fixture", ())
    bad = {
        "entity": "cost",
        "event": "priced-set",
        "reading": {
            "billing_version": 1,
            "resource_key": r.key,
            "charges": [transitions.billing_charge_line(c)["reading"]],
        },
    }
    history = transitions.billing_history((transitions.billing_resource_line(r), bad))
    assert not history.complete_sets
    assert not history.charges
    assert any("incomplete pricing envelope" in issue for issue in history.issues)


def test_earlier_compute_clock_keeps_its_own_cause_and_product_in_parent_rpc(tmp_path, monkeypatch):
    stop = START + timedelta(seconds=30)
    terminated = START + timedelta(seconds=120)
    r = replace(
        resource(),
        ended_at=None,
        dimensions={"compute-ended-at": stop.isoformat(), "interruption-cause": "provider", "product": "Linux/UNIX"},
    )
    newer = {
        "compute-ended-at": terminated.isoformat(),
        "resource-ended-at": terminated.isoformat(),
        "interruption-cause": "user",
        "product": "Linux/UNIX",
    }
    assert merge_dimensions(r.dimensions, newer)["interruption-cause"] == "provider"
    response = {
        "version": 1,
        "gone": True,
        "facts": {
            "server_id": r.server_id,
            "name": r.name,
            "created_at": START.isoformat(),
            "server_type": r.server_type,
            "location": r.location,
            "dimensions": newer,
        },
    }
    monkeypatch.setattr(
        runtime, "price_fleet_resource", lambda *_a, **_kw: runtime.CompletedProcess([], 0, json.dumps(response), "")
    )
    witnessed = LocalPricing(tmp_path / "config").witness(r, terminated + timedelta(seconds=10), timeout_s=1)
    assert witnessed.dimensions["compute-ended-at"] == stop.isoformat()
    assert witnessed.dimensions["interruption-cause"] == "provider"
    assert witnessed.dimensions["resource-ended-at"] == terminated.isoformat()
    response["facts"]["created_at"] = (START - timedelta(days=1)).isoformat()
    with pytest.raises(ValueError, match="generation"):
        LocalPricing(tmp_path / "config").witness(r, terminated + timedelta(seconds=10), timeout_s=1)


def test_terminal_raw_witness_closes_exact_previously_open_generation():
    open_resource = replace(resource(), ended_at=None)
    terminal = {
        "entity": "server",
        "event": "transition",
        "provider": open_resource.provider,
        "pool": open_resource.pool,
        "server_id": open_resource.server_id,
        "server": open_resource.name,
        "at": (START + timedelta(hours=2)).isoformat(),
        "to": "gone",
        "reading": {"created_at": START.isoformat(), "server_type": "type", "location": "zone"},
    }
    history = transitions.billing_history((transitions.billing_resource_line(open_resource), terminal))
    assert len(history.resources) == 1
    assert history.resources[0].ended_at == START + timedelta(hours=2)


def test_exact_owned_builder_receipt_supersedes_only_provisional_generation():
    provisional = replace(
        resource(),
        kind="builder",
        started_at=START + timedelta(seconds=1),
        ended_at=None,
        dimensions={"created-at-basis": "observed-create-response"},
    )
    actual = replace(
        provisional,
        started_at=START,
        dimensions={
            "created-at-basis": "provider-launch-time",
            "supersedes-created-at": provisional.started_at.isoformat(),
        },
    )
    history = transitions.billing_history(
        (transitions.billing_resource_line(provisional), transitions.billing_resource_line(actual))
    )
    assert history.resources == (actual,)


@pytest.mark.parametrize("segmented", [False, True])
def test_partial_success_whole_request_failure_then_recovery_preserves_component_set(tmp_path, segmented):
    r = resource()
    compute = Charge(r.key, "compute", START, r.ended_at, Decimal("7.20"), "USD", "fixture", ())
    compute_set = (compute,)
    if segmented:
        middle = START + timedelta(hours=1)
        compute_set = (
            replace(compute, ended_at=middle, amount=Decimal("3.60")),
            replace(compute, started_at=middle, amount=Decimal("3.60")),
        )
    root = Charge(r.key, "root-storage", START, r.ended_at, None, "USD", "fixture", (), "missing storage quote")
    calls = []

    def price(given):
        calls.append(given)
        if len(calls) == 2:
            raise OSError("whole pricing RPC unavailable")
        return (*compute_set, root if len(calls) == 1 else replace(root, amount=Decimal("0.10"), error=None))

    ctx, fleet = setup(tmp_path, price)
    ctx.journal.append([transitions.billing_resource_line(r)])
    assert billing_service.settle(ctx, fleet)
    first = transitions.billing_history(ctx.journal.history())
    assert len(first.charges) == len(compute_set) + 1
    assert costs.account(first.resources, (), first.charges).totals == {"USD": Decimal("7.20")}
    assert not costs.account(first.resources, (), first.charges).complete
    assert billing_service.settle(ctx, fleet)
    failed = transitions.billing_history(ctx.journal.history())
    assert failed.charges == first.charges
    assert costs.account(failed.resources, (), failed.charges).totals == {"USD": Decimal("7.20")}
    assert not costs.account(failed.resources, (), failed.charges).complete
    assert any("whole pricing RPC" in issue for issue in failed.issues)
    assert billing_service.settle(ctx, fleet) == ()
    recovered = transitions.billing_history(ctx.journal.history())
    assert len(calls) == 3
    assert not recovered.issues
    report = costs.account(recovered.resources, (), recovered.charges)
    assert report.complete
    assert report.totals == {"USD": Decimal("7.30")}


def test_injected_provider_port_cannot_escape_into_configured_real_pricing_child(world):
    world.write('billing_identity="alice@example.test"\n' + PERMANENT, {"worker-a-vm": IDLE})
    original = context.build()
    assert original.pricer is not None

    def supplied(_):
        pytest.fail("not called by composition")

    resolved = context.resolve(original, providers=supplied)
    assert resolved.providers is supplied
    assert resolved.pricer is None


def test_actual_fractional_provider_reading_journal_settlement_preserves_one_generation(tmp_path, monkeypatch):
    start = START + timedelta(microseconds=123456)
    end = START + timedelta(hours=2)

    class JournalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return end

    monkeypatch.setattr(journal_mod, "datetime", JournalClock)
    r = replace(resource(), started_at=start, ended_at=None)
    server = domain.CloudServer(
        r.server_id, r.name, r.server_type, r.location, "gone", start, reported=domain.Reported.GONE
    )
    reading = transitions._reading(server, None)
    assert reading["created_at"] == START.isoformat(timespec="seconds")  # core contract
    ctx, fleet = setup(
        tmp_path, lambda closed: (Charge(closed.key, "compute", start, end, Decimal("7.20"), "USD", "fixture", ()),)
    )
    user = initiator.of("alice@example.test")
    usage = Usage(r.key, r.name, "wid", "run", start, end, "alpha", user.identifier, user.canonical)
    ids = {"provider": r.provider, "pool": r.pool, "server_id": r.server_id, "server": r.name}
    terminal = transitions.line(
        "look", "controller", "transition", transitions.SERVER, ids, **{"from": "off", "to": "gone", "reading": reading}
    )
    terminal["at"] = end.isoformat()
    ctx.journal.append([transitions.billing_resource_line(r), transitions.billing_usage_line(usage), terminal])
    before = transitions.billing_history(ctx.journal.history())
    assert len(before.resources) == 1
    assert before.resources[0].started_at == start
    assert before.resources[0].ended_at == end
    assert before.usages[0].resource_key == r.key
    assert billing_service.settle(ctx, replace(fleet, observed_at=end)) == ()
    history = transitions.billing_history(ctx.journal.history())
    assert len(history.resources) == 1
    assert history.complete_sets == frozenset({r.key})
    report = costs.account(history.resources, history.usages, history.charges, issues=history.issues)
    assert report.complete
    assert report.totals == {"USD": Decimal("7.20")}
    assert [(row.run_id, row.seconds) for row in report.rows] == [("run", Decimal("7199.876544"))]


def test_billing_metadata_never_changes_phase_intent_or_live_run_links():
    r = resource()
    ids = {"provider": r.provider, "pool": r.pool, "server_id": r.server_id, "server": r.name}
    core = [
        transitions.line(
            "look", "controller", "transition", transitions.SERVER, ids, **{"to": "active", "intent": "draining"}
        ),
        transitions.line(
            "look",
            "controller",
            "transition",
            transitions.RUN,
            {**ids, "wid": "wid", "run_id": "run"},
            **{"to": "live"},
        ),
    ]
    use = Usage(r.key, r.name, "wid", "run", START, r.ended_at, "alpha", None)
    metadata = [
        transitions.billing_resource_line(r),
        transitions.billing_usage_line(use),
        transitions.billing_incomplete_usage(r.key, r.name, "wid", "run"),
    ]
    before = transitions.histories(core)
    assert before[r.server_id].phase is domain.Phase.ACTIVE
    assert before[r.server_id].intent is domain.phases.Intent.DRAINING
    assert set(before[r.server_id].runs) == {"run"}
    assert transitions.histories(core + metadata) == before
    assert transitions.histories(metadata) == {}


def test_invalid_git_billing_metadata_does_not_refuse_existing_execution(monkeypatch):
    from cassini import repo
    from cassini.fleet import service

    monkeypatch.setattr(service.config_mod, "load", lambda: None)
    monkeypatch.setattr(repo, "billing_identity", lambda: "bad,identity")
    assert service.user_billing_identity() is None


def test_provider_only_context_never_looks_up_optional_git_identity(world, monkeypatch):
    from cassini import repo

    world.write(PERMANENT, {"worker-a-vm": IDLE})
    monkeypatch.setattr(repo, "billing_identity", lambda: pytest.fail("read-only composition must not ask Git"))
    configured = context.build(provider_only=True)
    assert configured.config.machines[0].name == "worker-a-vm"


def test_full_context_treats_invalid_git_billing_metadata_as_unknown(world, monkeypatch):
    from cassini import repo

    world.write(PERMANENT, {"worker-a-vm": IDLE})
    monkeypatch.setattr(repo, "billing_identity", lambda: "bad,identity")
    configured = context.build()
    assert configured.initiator is None
    assert configured.creator("cassini fleet reconcile").canonical == "system:controller"


@pytest.mark.parametrize("provider_only", [False, True])
def test_bad_explicit_billing_config_is_still_refused(world, provider_only):
    from cassini.fleet.config import FleetConfigError

    world.write('billing_identity="bad,identity"\n' + PERMANENT, {"worker-a-vm": IDLE})
    with pytest.raises(FleetConfigError, match="billing_identity"):
        context.build(provider_only=provider_only)
