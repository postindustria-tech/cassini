"""Real SDK contracts against offline fixture bills; never a cloud call."""

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import boto3
import pytest
from botocore.stub import Stubber

from cassini.fleet.aws import AwsProvider
from cassini.fleet.billing import Resource
from cassini.fleet.hetzner import from_environment
from cassini.fleet.ports import ProviderError
from tests.test_fleet_hetzner import api as api

AT = datetime(2026, 11, 25, tzinfo=timezone.utc)


@pytest.fixture
def clients(monkeypatch, tmp_path):
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    session = boto3.Session(aws_access_key_id="fixture", aws_secret_access_key="fixture", region_name="eu-central-1")
    return session.client("ec2"), session.client("ssm"), session.client("pricing", region_name="us-east-1")


def resource(seconds=120, market="spot", **changes):
    start = changes.pop("started_at", AT)
    end = changes.pop("ended_at", start + timedelta(seconds=seconds))
    dimensions = {
        "market": market,
        "region": "eu-central-1",
        "product": "Linux/UNIX",
        "interruption-cause": "user",
        "created-at-basis": "provider-launch-time",
        "compute-ended-at": end.isoformat(),
        "resource-ended-at": end.isoformat(),
        **changes.pop("dimensions", {}),
    }
    return replace(
        Resource(
            "aws",
            "spot",
            "i-1234567890abcdef0",
            "spot-1",
            start,
            end,
            "m7a.12xlarge",
            "eu-central-1a",
            dimensions=dimensions,
        ),
        **changes,
    )


def test_spot_intra_hour_changes_do_not_change_billing_rate(clients):
    ec2, ssm, pricing = clients
    provider = AwsProvider(ec2, ssm, market="spot", pricing=pricing)
    r = resource()
    request = {
        "InstanceTypes": [r.server_type],
        "AvailabilityZone": r.location,
        "ProductDescriptions": ["Linux/UNIX"],
        "StartTime": AT,
        "EndTime": r.ended_at,
    }
    common = {"InstanceType": r.server_type, "AvailabilityZone": r.location, "ProductDescription": "Linux/UNIX"}
    with Stubber(ec2) as stub:
        stub.add_response(
            "describe_spot_price_history",
            {
                "SpotPriceHistory": [{**common, "Timestamp": AT + timedelta(seconds=60), "SpotPrice": "1.2000"}],
                "NextToken": "next",
            },
            request,
        )
        stub.add_response(
            "describe_spot_price_history",
            {"SpotPriceHistory": [{**common, "Timestamp": AT - timedelta(days=1), "SpotPrice": "0.6000"}]},
            {**request, "NextToken": "next"},
        )
        charges = provider.price_server(r)
        assert sum(c.amount for c in charges if c.component == "compute") == Decimal("0.020000000000")
        assert [c.amount for c in charges if c.component == "compute"] == [Decimal("0.02")]
        assert next(c for c in charges if c.component == "root-storage").amount is None
        stub.assert_no_pending_responses()


@pytest.mark.parametrize("duration,expected", [(1, "0.01"), (59, "0.01"), (60, "0.01"), (61, "0.010166666667")])
def test_spot_minimum60_seconds_not_an_hour(clients, duration, expected):
    ec2, ssm, pricing = clients
    r = resource(duration)
    with Stubber(ec2) as stub:
        stub.add_response(
            "describe_spot_price_history",
            {
                "SpotPriceHistory": [
                    {
                        "InstanceType": r.server_type,
                        "AvailabilityZone": r.location,
                        "ProductDescription": "Linux/UNIX",
                        "Timestamp": AT - timedelta(days=1),
                        "SpotPrice": "0.6000",
                    }
                ]
            },
        )
        assert AwsProvider(ec2, ssm, market="spot", pricing=pricing).price_server(r)[0].amount == Decimal(expected)


def test_spot_missing_predecessor_never_uses_todays_rate(clients):
    ec2, ssm, pricing = clients
    with Stubber(ec2) as stub:
        stub.add_response("describe_spot_price_history", {"SpotPriceHistory": []})
        with pytest.raises(ProviderError, match="effective price"):
            AwsProvider(ec2, ssm, market="spot", pricing=pricing).price_server(resource())


def product(effective="2020-01-01T00:00:00Z", rate="3.60"):
    return json.dumps(
        {
            "product": {
                "sku": "fixture-sku",
                "attributes": {
                    "regionCode": "eu-central-1",
                    "instanceType": "m7a.12xlarge",
                    "operatingSystem": "Linux",
                    "tenancy": "Shared",
                    "preInstalledSw": "NA",
                    "capacitystatus": "Used",
                    "operation": "RunInstances",
                },
            },
            "terms": {
                "OnDemand": {
                    "term": {
                        "effectiveDate": effective,
                        "priceDimensions": {
                            "rate": {"unit": "Hrs", "beginRange": "0", "endRange": "Inf", "pricePerUnit": {"USD": rate}}
                        },
                    }
                }
            },
        }
    )


def test_ondemand_price_list_sdk_and_historical_effective_date(clients):
    ec2, ssm, pricing = clients
    with Stubber(pricing) as stub:
        stub.add_response("get_products", {"PriceList": [product()]})
        charges = AwsProvider(ec2, ssm, market="on-demand", pricing=pricing).price_server(resource(30, "on-demand"))
        assert charges[0].amount == Decimal("0.06")
        assert "fixture-sku" in charges[0].provenance
    with Stubber(pricing) as stub:
        stub.add_response("get_products", {"PriceList": [product("2026-12-01T00:00:00Z")]})
        with pytest.raises(ProviderError, match="historical"):
            AwsProvider(ec2, ssm, market="on-demand", pricing=pricing).price_server(resource(30, "on-demand"))


@pytest.mark.parametrize("hours,expected", [("0.001", "0.25"), ("1", "0.25"), ("1.001", "0.50"), ("100", "10.00")])
def test_hetzner_real_http_sdk_net_started_hours_and_cap(api, monkeypatch, hours, expected):
    original = api.handle

    def handle(method, path, query, body):
        if path == "/v1/pricing":
            return 200, {
                "pricing": {
                    "currency": "EUR",
                    "vat_rate": "19.0",
                    "server_types": [
                        {
                            "name": "ccx63",
                            "prices": [
                                {
                                    "location": "hel1",
                                    "price_hourly": {"net": "0.25", "gross": "0.2975"},
                                    "price_monthly": {"net": "10.0", "gross": "11.9"},
                                }
                            ],
                        }
                    ],
                }
            }
        return original(method, path, query, body)

    monkeypatch.setattr(api, "handle", handle)
    r = resource(int(Decimal(hours) * 3600), provider="hetzner", pool="hetzner", server_type="ccx63", location="hel1")
    charge = from_environment().price_server(r)[0]
    assert charge.amount == Decimal(expected)
    assert charge.currency == "EUR"
    assert api.requests[-1]["path"] == "/pricing"


def test_hetzner_monthly_cap_resets_at_calendar_month(api, monkeypatch):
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
                                    {"location": "hel1", "price_hourly": {"net": "1"}, "price_monthly": {"net": "5"}}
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
    start = datetime(2026, 11, 30, tzinfo=timezone.utc)
    r = resource(
        provider="hetzner",
        pool="hetzner",
        started_at=start,
        ended_at=start + timedelta(days=2),
        server_type="ccx63",
        location="hel1",
    )
    charges = from_environment().price_server(r)
    assert len(charges) == 2
    assert sum(c.amount for c in charges) == Decimal(10)


def test_spot_request_budget_stops_even_when_every_page_has_more(clients):
    ec2, ssm, pricing = clients
    with Stubber(ec2) as stub:
        for index in range(8):
            stub.add_response("describe_spot_price_history", {"SpotPriceHistory": [], "NextToken": str(index)})
        with pytest.raises(ProviderError, match="eight SDK requests"):
            AwsProvider(ec2, ssm, market="spot", pricing=pricing).price_server(resource())
        stub.assert_no_pending_responses()


def test_provider_stop_clock_excludes_stopped_compute_but_not_disk(clients):
    ec2, ssm, pricing = clients
    r = resource(
        120,
        "on-demand",
        dimensions={
            "market": "on-demand",
            "region": "eu-central-1",
            "compute-ended-at": (AT + timedelta(seconds=60)).isoformat(),
        },
    )
    with Stubber(pricing) as stub:
        stub.add_response("get_products", {"PriceList": [product()]})
        charges = AwsProvider(ec2, ssm, market="on-demand", pricing=pricing).price_server(r)
    compute = [c for c in charges if c.component == "compute"]
    assert [c.amount for c in compute] == [Decimal("0.06"), Decimal(0)]
    assert compute[-1].ended_at == r.ended_at
    assert next(c for c in charges if c.component == "root-storage").amount is None


ROOT = {
    "root-az-configuration": "single-az",
    "root-type": "gp3",
    "root-gb": "600",
    "root-iops": "6000",
    "root-throughput": "500",
}


def history_record(at, price):
    return {
        "InstanceType": "m7a.12xlarge",
        "AvailabilityZone": "eu-central-1a",
        "ProductDescription": "Linux/UNIX",
        "Timestamp": at,
        "SpotPrice": price,
    }


def test_spot_floor_utc_predecessor_pages_and_hour_boundary(clients):
    ec2, ssm, pricing = clients
    r = resource(3600, started_at=AT + timedelta(minutes=30))
    request = {
        "InstanceTypes": [r.server_type],
        "AvailabilityZone": r.location,
        "ProductDescriptions": ["Linux/UNIX"],
        "StartTime": AT,
        "EndTime": r.ended_at,
    }
    with Stubber(ec2) as stub:
        stub.add_response(
            "describe_spot_price_history",
            {
                "SpotPriceHistory": [
                    history_record(AT + timedelta(minutes=75), "1.8"),
                    history_record(AT + timedelta(minutes=45), "1.2"),
                ],
                "NextToken": "second",
            },
            request,
        )
        stub.add_response(
            "describe_spot_price_history",
            {
                "SpotPriceHistory": [
                    history_record(AT + timedelta(minutes=15), ".9"),
                    history_record(AT - timedelta(days=1), ".6"),
                ]
            },
            {**request, "NextToken": "second"},
        )
        charges = AwsProvider(ec2, ssm, market="spot", pricing=pricing).price_server(r)
        compute = [c for c in charges if c.component == "compute"]
        assert [(c.started_at, c.ended_at, c.amount) for c in compute] == [
            (r.started_at, AT + timedelta(hours=1), Decimal(".3")),
            (AT + timedelta(hours=1), r.ended_at, Decimal(".6")),
        ]
        stub.assert_no_pending_responses()


def test_spot_launch_predecessor_is_not_utc_hour_predecessor(clients):
    ec2, ssm, pricing = clients
    with Stubber(ec2) as stub:
        stub.add_response(
            "describe_spot_price_history", {"SpotPriceHistory": [history_record(AT + timedelta(minutes=15), ".9")]}
        )
        with pytest.raises(ProviderError, match="effective price"):
            AwsProvider(ec2, ssm, market="spot", pricing=pricing).price_server(
                resource(120, started_at=AT + timedelta(minutes=30))
            )


@pytest.mark.parametrize("duration", [1, 59, 60, 3599])
def test_only_evidenced_provider_interruption_in_first_instance_hour_waives_compute(clients, duration):
    ec2, ssm, pricing = clients
    r = resource(duration, dimensions={"interruption-cause": "provider"})
    with Stubber(ec2), Stubber(pricing):
        charges = AwsProvider(ec2, ssm, market="spot", pricing=pricing).price_server(r)
    assert charges[0].amount == Decimal(0)
    assert charges[0].rule == "spot-provider-interruption-first-instance-hour"
    assert next(c for c in charges if c.component == "root-storage").amount is None


@pytest.mark.parametrize("duration", [3600, 3601])
def test_provider_interruption_at_or_after_first_hour_still_bills_compute(clients, duration):
    ec2, ssm, pricing = clients
    with Stubber(ec2) as stub:
        stub.add_response("describe_spot_price_history", {"SpotPriceHistory": [history_record(AT, ".6")]})
        charges = AwsProvider(ec2, ssm, market="spot", pricing=pricing).price_server(
            resource(duration, dimensions={"interruption-cause": "provider"})
        )
    assert sum(c.amount for c in charges if c.component == "compute") == (
        Decimal(".6") if duration == 3600 else Decimal(".600166666667")
    )


@pytest.mark.parametrize("missing", ["product", "interruption-cause", "compute-ended-at", "created-at-basis"])
def test_unknown_spot_facts_are_unpriced_never_free_or_assumed(clients, missing):
    ec2, ssm, pricing = clients
    r = resource(30, dimensions={"interruption-cause": "provider"})
    r = replace(r, dimensions={k: v for k, v in r.dimensions.items() if k != missing})
    with Stubber(ec2), Stubber(pricing):
        charges = AwsProvider(ec2, ssm, market="spot", pricing=pricing).price_server(r)
    assert charges[0].amount is None and charges[0].error


@pytest.mark.parametrize(
    "extra",
    [
        {"product": "SUSE Linux"},
        {"product": "Windows"},
        {"interruption-cause": "unknown"},
        {"created-at-basis": "observed-create-response"},
    ],
)
def test_unsupported_or_observed_spot_facts_do_not_claim_waiver(clients, extra):
    ec2, ssm, pricing = clients
    with Stubber(ec2), Stubber(pricing):
        charges = AwsProvider(ec2, ssm, market="spot", pricing=pricing).price_server(
            resource(30, dimensions={"interruption-cause": "provider", **extra})
        )
    assert charges[0].amount is None


def storage_product(unit, rate, attributes, effective="2020-01-01T00:00:00Z"):
    value = json.loads(product(effective, rate))
    value["product"]["attributes"] = {"regionCode": "eu-central-1", "ebsAzConfiguration": "single-az", **attributes}
    value["product"]["productFamily"] = value["product"]["attributes"].pop("productFamily", "Storage")
    value["terms"]["OnDemand"]["term"]["priceDimensions"]["rate"]["unit"] = unit
    return json.dumps(value)


def stub_root(stub):
    for unit, rate, attrs in [
        ("GB-Mo", ".08", {"volumeApiName": "gp3", "productFamily": "Storage"}),
        ("IOPS-Mo", ".005", {"group": "EBS IOPS", "volumeApiName": "gp3"}),
        ("GiBps-mo", "40.96", {"group": "EBS Throughput", "volumeApiName": "gp3"}),
    ]:
        filters = [
            {"Type": "TERM_MATCH", "Field": k, "Value": v}
            for k, v in {"regionCode": "eu-central-1", "ebsAzConfiguration": "single-az", **attrs}.items()
        ]
        stub.add_response(
            "get_products",
            {"PriceList": [storage_product(unit, rate, attrs)]},
            {"ServiceCode": "AmazonEC2", "Filters": filters, "MaxResults": 100},
        )


@pytest.mark.parametrize("duration,factor", [(30, Decimal(60)), (120, Decimal(120))])
def test_real_price_list_gp3_storage_iops_and_throughput_units(clients, duration, factor):
    ec2, ssm, pricing = clients
    r = resource(duration, "on-demand", dimensions=ROOT)
    with Stubber(pricing) as stub:
        stub.add_response("get_products", {"PriceList": [product()]})
        stub_root(stub)
        charges = AwsProvider(ec2, ssm, market="on-demand", pricing=pricing).price_server(r)
        amounts = {c.component: c.amount for c in charges}
        from cassini.fleet.billing import money

        assert amounts["root-storage"] == money(Decimal(48) * factor / (30 * 86400))
        assert amounts["root-iops"] == money(Decimal(15) * factor / (30 * 86400))
        assert amounts["root-throughput"] == money(Decimal(15) * factor / (30 * 86400))
        stub.assert_no_pending_responses()


def test_stopped_compute_and_waived_spot_still_have_full_root_bill(clients):
    ec2, ssm, pricing = clients
    r = resource(
        120,
        dimensions={
            **ROOT,
            "interruption-cause": "provider",
            "compute-ended-at": (AT + timedelta(seconds=30)).isoformat(),
        },
    )
    with Stubber(ec2), Stubber(pricing) as stub:
        stub_root(stub)
        charges = AwsProvider(ec2, ssm, market="spot", pricing=pricing).price_server(r)
    compute = [c for c in charges if c.component == "compute"]
    assert [c.amount for c in compute] == [Decimal(0), Decimal(0)]
    assert compute[-1].ended_at == r.ended_at
    assert next(c for c in charges if c.component == "root-storage").amount == Decimal(".002222222222")


@pytest.mark.parametrize(
    "field,value",
    [
        ("root-gb", "0"),
        ("root-gb", "-1"),
        ("root-gb", "0.5"),
        ("root-gb", "NaN"),
        ("root-gb", "Infinity"),
        ("root-gb", "65537"),
        ("root-iops", "0"),
        ("root-iops", "2999"),
        ("root-iops", "80001"),
        ("root-iops", "3000.5"),
        ("root-throughput", "0"),
        ("root-throughput", "124"),
        ("root-throughput", "2001"),
        ("root-throughput", "NaN"),
        ("root-throughput", "500.5"),
    ],
)
def test_invalid_gp3_physical_dimensions_remain_explicitly_unpriced(clients, field, value):
    ec2, ssm, pricing = clients
    with Stubber(pricing) as stub:
        stub.add_response("get_products", {"PriceList": [product()]})
        charges = AwsProvider(ec2, ssm, market="on-demand", pricing=pricing).price_server(
            resource(120, "on-demand", dimensions={**ROOT, field: value})
        )
    root = [c for c in charges if c.component.startswith("root-")]
    assert len(root) == 1 and root[0].amount is None and "gp3" in root[0].error


@pytest.mark.parametrize("dims", [{"root-gb": "1"}, {"root-gb": "10", "root-iops": "3000", "root-throughput": "1000"}])
def test_gp3_per_gib_iops_and_per_iops_throughput_bounds(clients, dims):
    ec2, ssm, pricing = clients
    with Stubber(pricing) as stub:
        stub.add_response("get_products", {"PriceList": [product()]})
        charges = AwsProvider(ec2, ssm, market="on-demand", pricing=pricing).price_server(
            resource(120, "on-demand", dimensions={**ROOT, **dims})
        )
    assert next(c for c in charges if c.component == "root-storage").amount is None


@pytest.mark.parametrize(
    "state,reason,cause",
    [
        ("terminated", "Server.SpotInstanceTermination", "provider"),
        ("stopped", "Server.SpotInstanceShutdown", "provider"),
        ("terminated", "Client.UserInitiatedShutdown", "user"),
        ("stopped", "Client.InstanceInitiatedShutdown", "user"),
        ("terminated", "Server.ScheduledStop", None),
        ("terminated", "Server.InternalError", None),
    ],
)
def test_real_describe_instances_captures_only_positive_terminal_billing_facts(clients, state, reason, cause):
    ec2, ssm, pricing = clients
    instance = {
        "InstanceId": "i-1234567890abcdef0",
        "LaunchTime": AT,
        "InstanceType": "m7a.12xlarge",
        "Placement": {"AvailabilityZone": "eu-central-1a"},
        "State": {"Name": state},
        "StateReason": {"Code": reason},
        "StateTransitionReason": "fixture (2026-11-25 00:02:00 GMT)",
        "InstanceLifecycle": "spot",
        "PlatformDetails": "Linux/UNIX",
    }
    with Stubber(ec2) as stub:
        stub.add_response(
            "describe_instances",
            {"Reservations": [{"Instances": [instance]}]},
            {"InstanceIds": [instance["InstanceId"]]},
        )
        server = AwsProvider(ec2, ssm, market="spot", pricing=pricing).read_server(instance["InstanceId"])
    dims = server.billing_dimensions
    assert dims["product"] == "Linux/UNIX"
    assert dims["created-at-basis"] == "provider-launch-time"
    assert dims.get("interruption-cause") == cause
    assert dims["compute-ended-at"] == (AT + timedelta(seconds=120)).isoformat()
    assert ("resource-ended-at" in dims) == (state == "terminated")


@pytest.mark.parametrize(
    "state,clock",
    [
        ("running", "fixture (2026-11-25 00:02:00 GMT)"),
        ("terminated", ""),
        ("stopped", "fixture (2026-02-31 00:02:00 GMT)"),
        ("terminated", "fixture (2026-11-24 23:59:59 GMT)"),
    ],
)
def test_stale_missing_or_invalid_provider_clock_cannot_become_billing_fact(clients, state, clock):
    ec2, ssm, pricing = clients
    instance = {
        "InstanceId": "i-1234567890abcdef0",
        "LaunchTime": AT,
        "InstanceType": "m7a.12xlarge",
        "Placement": {"AvailabilityZone": "eu-central-1a"},
        "State": {"Name": state},
        "StateReason": {"Code": "Server.SpotInstanceTermination"},
        "StateTransitionReason": clock,
        "InstanceLifecycle": "spot",
    }
    with Stubber(ec2) as stub:
        stub.add_response("describe_instances", {"Reservations": [{"Instances": [instance]}]})
        server = AwsProvider(ec2, ssm, market="spot", pricing=pricing).read_server(instance["InstanceId"])
    dims = server.billing_dimensions
    assert "product" not in dims
    assert "compute-ended-at" not in dims and "resource-ended-at" not in dims
    if state == "running":
        assert "interruption-cause" not in dims
    else:
        assert dims["compute-lifetime-uncertain"]


@pytest.mark.parametrize(
    "bad_clock",
    [
        AT.isoformat(),
        (AT - timedelta(seconds=1)).isoformat(),
        (AT + timedelta(days=1)).isoformat(),
        "2026-11-25T00:01:00",
    ],
)
def test_compute_clock_outside_aware_positive_lifetime_is_refused(clients, bad_clock):
    ec2, ssm, pricing = clients
    with Stubber(ec2), Stubber(pricing), pytest.raises(ProviderError):
        AwsProvider(ec2, ssm, market="spot", pricing=pricing).price_server(
            resource(120, dimensions={"compute-ended-at": bad_clock})
        )


def test_unpriced_compute_does_not_hide_known_storage_components(clients):
    ec2, ssm, pricing = clients
    r = resource(120, dimensions={**ROOT, "interruption-cause": "unknown"})
    with Stubber(ec2), Stubber(pricing) as stub:
        stub_root(stub)
        charges = AwsProvider(ec2, ssm, market="spot", pricing=pricing).price_server(r)
    assert charges[0].component == "compute" and charges[0].amount is None
    assert all(c.amount is not None for c in charges[1:])


@pytest.mark.parametrize("problem", ["future", "ambiguous", "unit"])
def test_ambiguous_or_too_new_storage_tariff_never_becomes_zero(clients, problem):
    ec2, ssm, pricing = clients
    attrs = {"volumeApiName": "gp3", "productFamily": "Storage"}
    candidates = [storage_product("GB-Mo", ".08", attrs)]
    if problem == "future":
        candidates = [storage_product("GB-Mo", ".08", attrs, "2026-12-01T00:00:00Z")]
    elif problem == "ambiguous":
        other = json.loads(candidates[0])
        other["product"]["sku"] = "different-sku"
        candidates.append(json.dumps(other))
    else:
        candidates = [storage_product("wrong-unit", ".08", attrs)]
    with Stubber(pricing) as stub:
        stub.add_response("get_products", {"PriceList": [product()]})
        stub.add_response("get_products", {"PriceList": candidates})
        r = resource(120, "on-demand", dimensions={**ROOT, "root-iops": "3000", "root-throughput": "125"})
        charges = AwsProvider(ec2, ssm, market="on-demand", pricing=pricing).price_server(r)
    root = next(c for c in charges if c.component == "root-storage")
    assert root.amount is None and "historical" in root.error


@pytest.mark.parametrize("kind", [None, "gp2"])
def test_unknown_or_unsupported_root_type_is_unpriced_without_catalogue_guess(clients, kind):
    ec2, ssm, pricing = clients
    dims = {k: v for k, v in ROOT.items() if k != "root-type"}
    if kind is not None:
        dims["root-type"] = kind
    with Stubber(pricing) as stub:
        stub.add_response("get_products", {"PriceList": [product()]})
        charges = AwsProvider(ec2, ssm, market="on-demand", pricing=pricing).price_server(
            resource(120, "on-demand", dimensions=dims)
        )
    root = next(c for c in charges if c.component == "root-storage")
    assert root.amount is None and "type" in root.error


def test_minimum_gp3_volume_and_included_performance_are_not_missing_storage(clients):
    ec2, ssm, pricing = clients
    with Stubber(pricing) as stub:
        stub.add_response("get_products", {"PriceList": [product()]})
        attrs = {"volumeApiName": "gp3", "productFamily": "Storage"}
        stub.add_response("get_products", {"PriceList": [storage_product("GB-Mo", ".08", attrs)]})
        charges = AwsProvider(ec2, ssm, market="on-demand", pricing=pricing).price_server(
            resource(
                60,
                "on-demand",
                dimensions={
                    "root-az-configuration": "single-az",
                    "root-type": "gp3",
                    "root-gb": "1",
                    "root-iops": "3000",
                    "root-throughput": "125",
                },
            )
        )
    assert [c.component for c in charges] == ["compute", "root-storage"]
    assert charges[1].amount is not None and charges[1].amount > 0


@pytest.mark.usefixtures("clients")
def test_create_captures_requested_gp3_dimensions_without_inventing_provider_clocks_or_os():
    from tests.test_fleet_aws import FakeAWS, _fleet_request, _provider, _request

    account = FakeAWS()
    provider = _provider(account, market="spot")
    server = provider.create_server(_request())
    params = _fleet_request(account)
    requested = params["LaunchTemplateConfigs"][0]["Overrides"][0]["BlockDeviceMappings"][0]["Ebs"]
    assert server.billing_dimensions["root-type"] == requested["VolumeType"] == "gp3"
    for key, field in [("root-gb", "VolumeSize"), ("root-iops", "Iops"), ("root-throughput", "Throughput")]:
        assert server.billing_dimensions[key] == str(requested[field])
    assert server.billing_dimensions["created-at-basis"] == "observed-create-response"
    assert "product" not in server.billing_dimensions and "compute-ended-at" not in server.billing_dimensions


def test_later_terminal_clock_does_not_erase_prior_unwitnessed_power_off(clients):
    ec2, ssm, pricing = clients
    r = resource(120, dimensions={"compute-lifetime-uncertain": "earlier powered-off state has no stop clock"})
    with Stubber(ec2), Stubber(pricing):
        charges = AwsProvider(ec2, ssm, market="spot", pricing=pricing).price_server(r)
    assert charges[0].amount is None and "earlier powered-off" in charges[0].error


def test_spot_more_than_sixteen_distinct_utc_hour_rates_retain_all_intervals(clients):
    from cassini.fleet.billing import validate_charges

    ec2, ssm, pricing = clients
    r = resource(18 * 3600)
    rates = [Decimal(".6") + Decimal(i) / 10 for i in range(18)]
    records = [history_record(AT + timedelta(hours=i), str(rate)) for i, rate in enumerate(rates)]
    with Stubber(ec2) as stub:
        stub.add_response("describe_spot_price_history", {"SpotPriceHistory": list(reversed(records))})
        charges = AwsProvider(ec2, ssm, market="spot", pricing=pricing).price_server(r)
    validate_charges(r, charges)
    compute = [c for c in charges if c.component == "compute"]
    assert len(compute) == 18
    assert [(c.started_at, c.ended_at, c.amount) for c in compute] == [
        (AT + timedelta(hours=i), AT + timedelta(hours=i + 1), rate) for i, rate in enumerate(rates)
    ]
    assert sum(c.amount for c in compute) == Decimal("26.1")
