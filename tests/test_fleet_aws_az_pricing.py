"""Captured public AWS catalogue replies; never a provider network call."""

import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.parsers import ResponseParserFactory
from botocore.stub import Stubber

from cassini.fleet.aws import AwsProvider
from cassini.fleet.billing import money
from tests.test_fleet_aws_native_billing import INSTANCE_ID, START, VOLUME_ID, native_instance, native_volume
from tests.test_fleet_pricing import clients as clients
from tests.test_fleet_pricing import product, resource


def catalogue():
    return json.loads((Path(__file__).parent / "fixtures/aws-gp3-az-catalogue.json").read_text())


def actual_single_az_catalogue():
    return json.loads((Path(__file__).parent / "fixtures/aws-gp3-single-az-filtered.json").read_text())


@pytest.mark.parametrize("mode,multiplier", [("single-az", Decimal(1)), ("multi-az-1", Decimal(2))])
@pytest.mark.parametrize("reverse", [False, True])
def test_actual_two_tariffs_select_physical_configuration_not_first_or_cheapest(clients, mode, multiplier, reverse):
    ec2, ssm, pricing = clients
    provider = AwsProvider(ec2, ssm, market="on-demand", pricing=pricing)
    r = resource(
        60,
        "on-demand",
        started_at=datetime(2026, 12, 4, 14, 2, 33, tzinfo=timezone.utc),
        dimensions={
            "root-type": "gp3",
            "root-gb": "600",
            "root-iops": "6000",
            "root-throughput": "500",
            "root-az-configuration": mode,
        },
    )
    seen = []
    pricing.meta.events.register(
        "before-parameter-build.pricing.GetProducts", lambda params, **_: seen.append(params.copy())
    )
    with Stubber(pricing) as stub:
        stub.add_response("get_products", {"PriceList": [product()]})
        for component, reply in catalogue().items():
            if mode == "single-az":
                # Exact full native SDK reply from the separately captured
                # ebsAzConfiguration=single-az TERM_MATCH diagnostic.
                stub.add_response("get_products", actual_single_az_catalogue()[component])
            else:
                # Multi-AZ API emulation selects the corresponding actual
                # captured tariff by identity, independent of price or order.
                entries = list(reversed(reply["PriceList"])) if reverse else reply["PriceList"]
                selected = [
                    entry
                    for entry in entries
                    if json.loads(entry)["product"]["attributes"]["ebsAzConfiguration"] == mode
                ]
                assert len(selected) == 1
                stub.add_response("get_products", {"PriceList": selected})
        charges = provider.price_server(r)
        stub.assert_no_pending_responses()
    amounts = {c.component: c.amount for c in charges}
    # Actual captured Frankfurt monthly rates: .0952/GiB, .006/extraIOPS,
    # 48.7424/GiBps (375 extra MiBps /1024); multi-AZ is independently2x.
    month = Decimal(60) / Decimal(30 * 86400)
    assert amounts["root-storage"] == money(Decimal(".0952") * 600 * month * multiplier)
    assert amounts["root-iops"] == money(Decimal(".006") * 3000 * month * multiplier)
    assert amounts["root-throughput"] == money(Decimal("48.7424") * Decimal(375) / 1024 * month * multiplier)
    for request in seen[1:]:
        assert {"Type": "TERM_MATCH", "Field": "ebsAzConfiguration", "Value": mode} in request["Filters"]


def test_native_sdk_model_can_preserve_multi_az_response_before_absence_is_single(clients):
    ec2, _, _ = clients
    shape = ec2.meta.service_model.shape_for("Volume")
    assert "MultiAvailabilityZoneConfiguration" in shape.members
    configuration = shape.members["MultiAvailabilityZoneConfiguration"]
    assert "ConfigurationType" in configuration.members


@pytest.mark.parametrize(
    "bad", [None, {}, {"ConfigurationType": "single-az"}, {"ConfigurationType": "multi-az-2"}, "multi-az-1"]
)
def test_present_unknown_or_malformed_native_multi_az_configuration_stays_unpriced(clients, monkeypatch, bad):
    ec2, ssm, pricing = clients
    volume = native_volume()
    volume["MultiAvailabilityZoneConfiguration"] = bad
    monkeypatch.setattr(ec2, "describe_volumes", lambda **_: {"Volumes": [volume]})
    provider = AwsProvider(ec2, ssm, market="on-demand", pricing=pricing, root_reader_factory=lambda: ec2)
    with Stubber(ec2) as stub:
        stub.add_response(
            "describe_instances", {"Reservations": [{"Instances": [native_instance(root=True, state="running")]}]}
        )
        server = provider.read_server(INSTANCE_ID, START)
        stub.assert_no_pending_responses()
    assert server.status == "running" and server.billing_dimensions["root-gb"] == "600"
    assert "root-az-configuration" not in server.billing_dimensions
    check_unpriced_configuration(provider, pricing, dict(server.billing_dimensions))


def check_unpriced_configuration(provider, pricing, dims):
    with Stubber(pricing) as stub:
        stub.add_response("get_products", {"PriceList": [product()]})
        charges = provider.price_server(resource(60, "on-demand", dimensions=dims))
        stub.assert_no_pending_responses()
    root = [c for c in charges if c.component.startswith("root-")]
    assert len(root) == 1 and root[0].amount is None and "availability configuration" in root[0].error


@pytest.mark.parametrize("nested", [False, True])
def test_incapable_native_sdk_model_never_turns_parsed_absence_into_single_az(clients, nested):
    ec2, ssm, pricing = clients
    members = (
        {"MultiAvailabilityZoneConfiguration": SimpleNamespace(members={"ConfigurationType": None})} if nested else {}
    )
    reader = SimpleNamespace(
        meta=SimpleNamespace(service_model=SimpleNamespace(shape_for=lambda _: SimpleNamespace(members=members))),
        describe_volumes=lambda **_: {"Volumes": [native_volume()]},
    )
    provider = AwsProvider(ec2, ssm, market="on-demand", pricing=pricing, root_reader_factory=lambda: reader)
    with Stubber(ec2) as stub:
        stub.add_response(
            "describe_instances", {"Reservations": [{"Instances": [native_instance(root=True, state="running")]}]}
        )
        server = provider.read_server(INSTANCE_ID, START)
        stub.assert_no_pending_responses()
    assert server.billing_dimensions["root-gb"] == "600" and server.status == "running"
    assert "root-az-configuration" not in server.billing_dimensions
    check_unpriced_configuration(provider, pricing, dict(server.billing_dimensions))


@pytest.mark.parametrize("mode", ["single-az", "multi-az-1"])
def test_native_supported_model_preserves_physical_mode_with_one_active_attachment(clients, mode):
    ec2, ssm, _ = clients
    volume = native_volume()
    volume["AvailabilityZone"] = "eu-central-1b"
    if mode == "multi-az-1":
        volume["MultiAvailabilityZoneConfiguration"] = {"ConfigurationType": "multi-az-1"}
    provider = AwsProvider(ec2, ssm, market="on-demand", root_reader_factory=lambda: ec2)
    with Stubber(ec2) as stub:
        stub.add_response(
            "describe_instances", {"Reservations": [{"Instances": [native_instance(root=True, state="running")]}]}
        )
        stub.add_response("describe_volumes", {"Volumes": [volume]}, {"VolumeIds": [VOLUME_ID]})
        server = provider.read_server(INSTANCE_ID, START)
        stub.assert_no_pending_responses()
    assert server.billing_dimensions["root-az-configuration"] == mode


def test_filtered_catalogue_rejects_mixed_response_instead_of_skipping_or_choosing(clients):
    ec2, ssm, pricing = clients
    provider = AwsProvider(ec2, ssm, market="on-demand", pricing=pricing)
    dims = {
        "root-type": "gp3",
        "root-gb": "600",
        "root-iops": "6000",
        "root-throughput": "500",
        "root-az-configuration": "single-az",
    }
    with Stubber(pricing) as stub:
        stub.add_response("get_products", {"PriceList": [product()]})
        for reply in catalogue().values():
            stub.add_response("get_products", reply)
        charges = provider.price_server(
            resource(60, "on-demand", started_at=datetime(2026, 12, 4, 14, 2, 33, tzinfo=timezone.utc), dimensions=dims)
        )
        stub.assert_no_pending_responses()
    roots = [c for c in charges if c.component.startswith("root-")]
    assert len(roots) == 3 and all(c.amount is None and "different product" in c.error for c in roots)


def test_maintained_native_sdk_parser_preserves_multi_az_wire_field(clients):
    ec2, _, _ = clients
    body = b"""<DescribeVolumesResponse xmlns="http://ec2.amazonaws.com/doc/2016-11-15/">
    <requestId>fixture</requestId><volumeSet><item><volumeId>vol-0123456789abcdef0</volumeId>
    <availabilityZone>eu-central-1b</availabilityZone>
    <multiAvailabilityZoneConfiguration><configurationType>multi-az-1</configurationType>
    <standbyAvailabilityZoneSet><item><availabilityZone>eu-central-1a</availabilityZone></item></standbyAvailabilityZoneSet>
    </multiAvailabilityZoneConfiguration></item></volumeSet></DescribeVolumesResponse>"""
    operation = ec2.meta.service_model.operation_model("DescribeVolumes")
    parsed = (
        ResponseParserFactory()
        .create_parser(ec2.meta.service_model.protocol)
        .parse({"body": body, "headers": {}, "status_code": 200}, operation.output_shape)
    )
    volume = parsed["Volumes"][0]
    assert volume["AvailabilityZone"] == "eu-central-1b"
    assert volume["MultiAvailabilityZoneConfiguration"]["ConfigurationType"] == "multi-az-1"
