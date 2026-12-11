"""Offline SDK responses through service, fixed worker, real JSONL and CLI.

These demonstrate source repair, not live provider pricing or bill acceptance.
"""

import io
import json
from contextlib import redirect_stdout
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

from botocore.stub import Stubber
from typer.testing import CliRunner

from cassini import runtime
from cassini.fleet import billing_service, cli, domain, pricing_worker, transitions
from cassini.fleet.aws import AwsProvider
from cassini.fleet.hetzner import from_environment
from cassini.fleet.pricing_transport import LocalPricing
from tests.test_fleet_billing_settlement import setup
from tests.test_fleet_hetzner import api as api
from tests.test_fleet_pricing import clients as clients
from tests.test_fleet_pricing import resource as aws_resource
from tests.test_fleet_pricing_metadata import blank, server


def local_report(ctx, monkeypatch):
    ctx.config.path.write_text('[[machine]]\nname="fixture"\nmax_runs=1\n')
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(ctx.config.path))
    monkeypatch.setenv("CASSINI_FLEET_JOURNAL", str(ctx.journal.path))
    result = CliRunner().invoke(cli.app, ["costs", "--json"])
    return result, json.loads(result.stdout)


def test_offline_aws_blank_history_fixed_worker_sdk_charge_and_real_cli(tmp_path, monkeypatch, clients):
    ec2, ssm, pricing = clients
    r = aws_resource(pool="pool", name="pool-1")
    ctx, fleet = setup(tmp_path, lambda _: None)
    old = blank()
    old.update(server_id=r.server_id, server=r.name)
    old["reading"].update(started_at=r.started_at.isoformat(), ended_at=r.ended_at.isoformat())
    ctx.journal.append([old])
    provider = AwsProvider(ec2, ssm, market="spot", pricing=pricing)
    provider_context = SimpleNamespace(config=ctx.config, providers=lambda _: provider)
    operations = []

    def fixed_worker(request, **_kwargs):
        operations.append(json.loads(request)["operation"])
        output = io.StringIO()
        with monkeypatch.context() as scoped, redirect_stdout(output):
            scoped.setattr(pricing_worker.sys, "stdin", io.StringIO(request))
            scoped.setattr(pricing_worker.context, "build", lambda *_a, **_k: provider_context)
            pricing_worker.main()
        return runtime.CompletedProcess([], 0, output.getvalue(), "")

    monkeypatch.setattr(runtime, "price_fleet_resource", fixed_worker)
    ctx.pricer = LocalPricing(ctx.config.path)
    instance = {
        "InstanceId": r.server_id,
        "InstanceType": r.server_type,
        "LaunchTime": r.started_at,
        "Placement": {"AvailabilityZone": r.location},
        "State": {"Name": "terminated"},
        "InstanceLifecycle": "spot",
        "PlatformDetails": "Linux/UNIX",
        "StateReason": {"Code": "Client.UserInitiatedShutdown"},
        "StateTransitionReason": "User initiated (2026-11-25 00:02:00 GMT)",
        "Tags": [{"Key": "Name", "Value": r.name}],
    }
    with Stubber(ec2) as stub:
        stub.add_response(
            "describe_instances", {"Reservations": [{"Instances": [instance]}]}, {"InstanceIds": [r.server_id]}
        )
        stub.add_response(
            "describe_spot_price_history",
            {
                "SpotPriceHistory": [
                    {
                        "InstanceType": r.server_type,
                        "AvailabilityZone": r.location,
                        "ProductDescription": "Linux/UNIX",
                        "Timestamp": r.started_at,
                        "SpotPrice": "0.60",
                    }
                ]
            },
            {
                "InstanceTypes": [r.server_type],
                "AvailabilityZone": r.location,
                "ProductDescriptions": ["Linux/UNIX"],
                "StartTime": r.started_at,
                "EndTime": r.ended_at,
            },
        )
        errors = billing_service.settle(ctx, fleet)
        assert errors and all("root-storage" in error for error in errors)
        stub.assert_no_pending_responses()
    history = transitions.billing_history(ctx.journal.history())
    assert (history.resources[0].server_type, history.resources[0].location) == (r.server_type, r.location)
    assert history.resources[0].ended_at == r.ended_at
    assert sum(c.amount for c in history.charges if c.amount is not None) == Decimal("0.02")
    assert operations == ["read-server", "price-server"]
    monkeypatch.setattr(
        runtime,
        "price_fleet_resource",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("report must not price")),
    )
    result, report = local_report(ctx, monkeypatch)
    assert result.exit_code == 1  # unknown physical root storage stays honest
    assert Decimal(report["totals"]["USD"]) == Decimal("0.02")
    assert any(row["amount"] is not None for row in report["rows"])
    assert report["bill_reconciled"] is False


def test_offline_hetzner_gone_metadata_real_pricing_sdk_journal_cli(tmp_path, monkeypatch, api):
    ctx, fleet = setup(tmp_path, lambda _: None)
    pool = replace(ctx.config.pools[0], provider=domain.Provider.HETZNER, aws=None)
    ctx.config = replace(ctx.config, pools=(pool,))
    fleet = replace(fleet, pools=(pool,))
    old = blank()
    old["provider"] = "hetzner"
    ctx.journal.append([old])
    original = api.handle
    monkeypatch.setattr(
        api,
        "handle",
        lambda method, path, query, body: (
            (
                200,
                {
                    "pricing": {
                        "currency": "EUR",
                        "server_types": [
                            {
                                "name": "ccx63",
                                "prices": [
                                    {"location": "hel1", "price_hourly": {"net": "1"}, "price_monthly": {"net": "100"}}
                                ],
                            }
                        ],
                    }
                },
            )
            if path == "/v1/pricing"
            else original(method, path, query, body)
        ),
    )
    ctx.providers = lambda _: from_environment()
    machine = domain.ephemeral_machine(
        server(server_type="ccx63", location="hel1", reported=domain.Reported.GONE), pool
    )
    assert billing_service.settle(ctx, replace(fleet, gone=(machine,))) == ()
    result, report = local_report(ctx, monkeypatch)
    assert result.exit_code == 0
    assert Decimal(report["totals"]["EUR"]) == Decimal(2)
    assert report["bill_reconciled"] is False
