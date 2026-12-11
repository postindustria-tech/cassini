"""Native DescribeInstances facts must survive canonical journal and pricing.

The first live acceptance instance exposed this exact untagged SDK shape.
Provider replies below are offline SDK fixtures, not a live acceptance claim.
"""

import io
import json
import threading
import time
from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import boto3
import pytest
from botocore.exceptions import ReadTimeoutError
from botocore.stub import Stubber
from typer.testing import CliRunner

from cassini import runtime
from cassini.fleet import aws, billing_service, cli, domain, pricing_worker, transitions
from cassini.fleet.aws import AwsProvider
from cassini.fleet.billing import Resource
from cassini.fleet.pricing_transport import LocalPricing
from tests.test_fleet_billing_settlement import setup
from tests.test_fleet_pricing import clients as clients
from tests.test_fleet_pricing import product, stub_root

START = datetime(2026, 12, 4, 13, 6, 4, tzinfo=timezone.utc)
END = datetime(2026, 12, 4, 13, 6, 10, tzinfo=timezone.utc)
INSTANCE_ID = "i-041dd08998df76e5b"
VOLUME_ID = "vol-0123456789abcdef0"


def native_instance(*, root=False, state="terminated"):
    raw = {
        "InstanceId": INSTANCE_ID,
        "InstanceType": "m7a.12xlarge",
        "LaunchTime": START,
        "Placement": {"AvailabilityZone": "eu-central-1b"},
        "State": {"Name": state},
        "PlatformDetails": "Linux/UNIX",
        "StateReason": {"Code": "Client.UserInitiatedShutdown"},
        "StateTransitionReason": "User initiated (2026-12-04 13:06:10 GMT)",
        "Tags": [{"Key": "Name", "Value": "pool-1"}],
    }
    if root:
        raw.update(
            RootDeviceType="ebs",
            RootDeviceName="/dev/sda1",
            BlockDeviceMappings=[
                {
                    "DeviceName": "/dev/sda1",
                    "Ebs": {"VolumeId": VOLUME_ID, "DeleteOnTermination": True, "AttachTime": START},
                }
            ],
        )
    return raw


def native_volume(*, created_at=START):
    return {
        "VolumeId": VOLUME_ID,
        "VolumeType": "gp3",
        "Size": 600,
        "Iops": 6000,
        "Throughput": 500,
        "CreateTime": created_at,
        "Attachments": [{"InstanceId": INSTANCE_ID, "Device": "/dev/sda1", "AttachTime": START}],
    }


@pytest.mark.parametrize("with_root,root_created_offset_us", [(False, 0), (True, 0), (True, 163000)])
def test_native_untagged_instance_journal_fixed_worker_and_cli_get_money(
    tmp_path, monkeypatch, clients, with_root, root_created_offset_us
):
    ec2, ssm, pricing = clients
    provider = AwsProvider(ec2, ssm, root_reader_factory=lambda: ec2, market="on-demand", pricing=pricing)
    ctx, fleet = setup(tmp_path, lambda _: None)
    pool = replace(ctx.config.pools[0], aws=domain.AwsOptions("fixture", domain.Market.ON_DEMAND, region=None))
    assert pool.aws.region is None and ec2.meta.region_name == "eu-central-1"
    ctx.config = replace(ctx.config, pools=(pool,))
    fleet = replace(fleet, pools=(pool,), observed_at=END)
    if with_root:
        with Stubber(ec2) as stub:
            stub.add_response(
                "describe_instances", {"Reservations": [{"Instances": [native_instance(root=True, state="running")]}]}
            )
            stub.add_response(
                "describe_volumes",
                {"Volumes": [native_volume(created_at=START + timedelta(microseconds=root_created_offset_us))]},
                {"VolumeIds": [VOLUME_ID]},
            )
            alive = provider.read_server(INSTANCE_ID, START)
            stub.assert_no_pending_responses()
        ctx.journal.append(
            [
                transitions.billing_resource_line(
                    Resource(
                        "aws",
                        pool.name,
                        alive.id,
                        alive.name,
                        alive.created_at,
                        None,
                        alive.server_type,
                        alive.location,
                        dimensions=alive.billing_dimensions,
                    )
                )
            ]
        )
    with Stubber(ec2) as stub:
        # Terminal instances may already have no attached volume. The earlier
        # positive witness belongs to this exact provider LaunchTime generation.
        stub.add_response(
            "describe_instances", {"Reservations": [{"Instances": [native_instance()]}]}, {"InstanceIds": [INSTANCE_ID]}
        )
        server = provider.read_server(INSTANCE_ID, START)
        stub.assert_no_pending_responses()
    # No field comes from today's pool settings or an observed-create clock.
    resource = Resource(
        "aws",
        pool.name,
        server.id,
        server.name,
        server.created_at,
        END,
        server.server_type,
        server.location,
        dimensions=server.billing_dimensions,
    )
    ctx.journal.append([transitions.billing_resource_line(resource)])
    worker_context = SimpleNamespace(config=ctx.config, providers=lambda _: provider)
    operations = []

    def fixed_worker(request, **_kwargs):
        operations.append(json.loads(request)["operation"])
        output = io.StringIO()
        with monkeypatch.context() as scoped, redirect_stdout(output):
            scoped.setattr(pricing_worker.sys, "stdin", io.StringIO(request))
            scoped.setattr(pricing_worker.context, "build", lambda *_a, **_k: worker_context)
            pricing_worker.main()
        return runtime.CompletedProcess([], 0, output.getvalue(), "")

    monkeypatch.setattr(runtime, "price_fleet_resource", fixed_worker)
    ctx.pricer = LocalPricing(ctx.config.path)
    with Stubber(pricing) as stub:
        stub.add_response("get_products", {"PriceList": [product(rate="3.4992")]})
        if with_root:
            stub_root(stub)
        errors = billing_service.settle(ctx, fleet)
        assert errors == () if with_root else errors and all("root-storage" in error for error in errors)
        stub.assert_no_pending_responses()
    history = transitions.billing_history(ctx.journal.history())
    assert history.resources[0].started_at == START
    assert history.resources[0].dimensions["region"] == "eu-central-1"
    expected = Decimal("0.05832")
    amounts = {c.component: c.amount for c in history.charges}
    if with_root:
        # Independent arithmetic: 60s minimum / 30day month; 600GiB at .08,
        # 3000 extra IOPS at .005, 375MiB/s / 1024 at40.96 GiB/s-month.
        assert amounts == {
            "compute": Decimal("0.05832"),
            "root-storage": Decimal("0.001111111111"),
            "root-iops": Decimal("0.000347222222"),
            "root-throughput": Decimal("0.000347222222"),
        }
        assert history.resources[0].dimensions["root-volume-id"] == VOLUME_ID
        assert history.resources[0].dimensions["root-az-configuration"] == "single-az"
        assert (
            history.resources[0].dimensions["root-created-at"]
            == (START + timedelta(microseconds=root_created_offset_us)).isoformat()
        )
        assert history.resources[0].dimensions["root-attached-at"] == START.isoformat()
        expected += Decimal("0.001111111111") + Decimal("0.000347222222") * 2
    assert sum(c.amount for c in history.charges if c.amount is not None) == expected
    assert operations == ["price-server"]
    ctx.config.path.write_text('[[machine]]\nname="fixture"\nmax_runs=1\n')
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(ctx.config.path))
    monkeypatch.setenv("CASSINI_FLEET_JOURNAL", str(ctx.journal.path))
    result = CliRunner().invoke(cli.app, ["costs", "--json"])
    report = json.loads(result.stdout)
    assert result.exit_code == (0 if with_root else 1)
    assert Decimal(report["totals"]["USD"]) == expected


def test_native_read_captures_actual_attached_root_physical_dimensions(clients):
    ec2, ssm, pricing = clients
    provider = AwsProvider(
        ec2,
        ssm,
        root_reader_factory=lambda: ec2,
        market="on-demand",
        root_volume_gb=1,
        root_iops=3000,
        root_throughput_mibps=125,
    )
    with Stubber(ec2) as stub:
        stub.add_response(
            "describe_instances",
            {"Reservations": [{"Instances": [native_instance(root=True, state="running")]}]},
            {"InstanceIds": [INSTANCE_ID]},
        )
        stub.add_response("describe_volumes", {"Volumes": [native_volume()]}, {"VolumeIds": [VOLUME_ID]})
        server = provider.read_server(INSTANCE_ID, START)
        assert dict(server.billing_dimensions) == {
            "market": "on-demand",
            "created-at-basis": "provider-launch-time",
            "product": "Linux/UNIX",
            "root-az-configuration": "single-az",
            "region": "eu-central-1",
            "root-type": "gp3",
            "root-gb": "600",
            "root-iops": "6000",
            "root-throughput": "500",
            "root-volume-id": VOLUME_ID,
            "root-created-at": START.isoformat(),
            "root-attached-at": START.isoformat(),
        }
        stub.assert_no_pending_responses()


@pytest.mark.parametrize("method", ["read", "list"])
def test_native_methods_keep_region_when_optional_volume_permission_denied(clients, method):
    ec2, ssm, _ = clients
    provider = AwsProvider(ec2, ssm, root_reader_factory=lambda: ec2, market="on-demand")
    raw = native_instance(root=True, state="running")
    # Request tags cannot substitute for physical disk evidence after a denied read.
    raw["Tags"].extend(
        {"Key": "cassini.billing-" + k, "Value": v}
        for k, v in {
            "region": "wrong-region",
            "root-type": "gp3",
            "root-gb": "600",
            "root-iops": "6000",
            "root-throughput": "500",
        }.items()
    )
    with Stubber(ec2) as stub:
        stub.add_response("describe_instances", {"Reservations": [{"Instances": [raw]}]})
        stub.add_client_error("describe_volumes", "UnauthorizedOperation")
        if method == "read":
            result = provider.read_server(INSTANCE_ID, START)
        elif method == "list":
            (result,) = provider.list_servers("cassini.pool=fixture")
        assert result.id == INSTANCE_ID and result.created_at == START
        assert result.billing_dimensions["region"] == "eu-central-1"
        assert not any(key.startswith("root-") for key in result.billing_dimensions)
        assert result.status == "running"
        stub.assert_no_pending_responses()


def test_native_set_labels_returns_region_despite_missing_volume(clients):
    ec2, ssm, _ = clients
    provider = AwsProvider(ec2, ssm, root_reader_factory=lambda: ec2, market="on-demand")
    with Stubber(ec2) as stub:
        for _ in range(2):
            stub.add_response(
                "describe_instances", {"Reservations": [{"Instances": [native_instance(root=True, state="running")]}]}
            )
        stub.add_client_error("describe_volumes", "InvalidVolume.NotFound")
        server = provider.set_labels(INSTANCE_ID, {})
        assert server.id == INSTANCE_ID and server.billing_dimensions["region"] == "eu-central-1"
        stub.assert_no_pending_responses()


@pytest.mark.parametrize(
    "bad",
    [
        "foreign-volume",
        "foreign-instance",
        "foreign-device",
        "multiple-attachments",
        "missing-created",
        "naive-created",
        "missing-attached",
        "naive-attached",
        "mismatched-attachment",
        "duplicate-volume",
        "bad-reply",
        "timeout",
    ],
)
def test_optional_root_witness_never_breaks_valid_instance_or_invents_root(clients, monkeypatch, bad):
    ec2, ssm, _ = clients
    provider = AwsProvider(ec2, ssm, root_reader_factory=lambda: ec2, market="on-demand")
    volume = deepcopy(native_volume())
    if bad == "foreign-volume":
        volume["VolumeId"] = "vol-11111111111111111"
    if bad == "foreign-instance":
        volume["Attachments"][0]["InstanceId"] = "i-11111111111111111"
    if bad == "foreign-device":
        volume["Attachments"][0]["Device"] = "/dev/sdf"
    if bad == "multiple-attachments":
        volume["Attachments"].append(deepcopy(volume["Attachments"][0]))
    if bad == "missing-created":
        volume.pop("CreateTime")
    if bad == "naive-created":
        volume["CreateTime"] = START.replace(tzinfo=None)
    if bad == "missing-attached":
        volume["Attachments"][0].pop("AttachTime")
    if bad == "naive-attached":
        volume["Attachments"][0]["AttachTime"] = START.replace(tzinfo=None)
    if bad == "mismatched-attachment":
        volume["Attachments"][0]["AttachTime"] = START + timedelta(seconds=1)
    calls = []

    def describe(**kwargs):
        calls.append(kwargs)
        if bad == "timeout":
            raise ReadTimeoutError(endpoint_url="https://offline.invalid")
        if bad == "bad-reply":
            return {"Volumes": {"VolumeId": VOLUME_ID}}
        return {"Volumes": [volume, volume] if bad == "duplicate-volume" else [volume]}

    monkeypatch.setattr(ec2, "describe_volumes", describe)
    with Stubber(ec2) as stub:
        stub.add_response(
            "describe_instances", {"Reservations": [{"Instances": [native_instance(root=True, state="running")]}]}
        )
        server = provider.read_server(INSTANCE_ID, START)
        stub.assert_no_pending_responses()
    assert calls == [{"VolumeIds": [VOLUME_ID]}]
    assert server.id == INSTANCE_ID and server.created_at == START and server.status == "running"
    assert server.billing_dimensions["region"] == "eu-central-1"
    assert not any(key.startswith("root-") for key in server.billing_dimensions)


def test_native_list_uses_one_bounded_bulk_volume_read_for_all_pages(clients):
    ec2, ssm, _ = clients
    provider = AwsProvider(ec2, ssm, root_reader_factory=lambda: ec2, market="on-demand")
    instances, volumes = [], []
    for number in range(105):
        raw, volume = native_instance(root=True, state="running"), native_volume()
        identity, disk = f"i-{number:017x}", f"vol-{number:017x}"
        raw["InstanceId"] = identity
        raw["BlockDeviceMappings"][0]["Ebs"]["VolumeId"] = disk
        volume["VolumeId"] = disk
        volume["Attachments"][0]["InstanceId"] = identity
        instances.append(raw)
        volumes.append(volume)
    with Stubber(ec2) as stub:
        stub.add_response("describe_instances", {"Reservations": [{"Instances": instances[:50]}], "NextToken": "next"})
        stub.add_response("describe_instances", {"Reservations": [{"Instances": instances[50:]}]})
        stub.add_response(
            "describe_volumes", {"Volumes": volumes[:100]}, {"VolumeIds": [v["VolumeId"] for v in volumes[:100]]}
        )
        servers = provider.list_servers("cassini.pool=fixture")
        stub.assert_no_pending_responses()
    assert len(servers) == 105 and all(s.billing_dimensions["region"] == "eu-central-1" for s in servers)
    assert sum("root-gb" in s.billing_dimensions for s in servers) == 100


def same_session_connect(monkeypatch, clients, *, endpoint=None):
    ec2, ssm, _ = clients
    session = boto3.Session(aws_access_key_id="fixture", aws_secret_access_key="fixture", region_name="eu-central-1")
    calls, readers = [], []

    def client(service, **kwargs):
        calls.append((service, kwargs))
        if service == "ssm":
            return ssm
        if len([c for c in calls if c[0] == "ec2"]) == 1:
            return ec2
        reader = session.client(service, endpoint_url=endpoint, **kwargs)
        readers.append(reader)
        return reader

    class Session:
        def client(self, service, **kwargs):
            return client(service, **kwargs)

    observed = []

    def create_session(**kwargs):
        observed.append(kwargs)
        return Session()

    monkeypatch.setattr(aws.boto3, "Session", create_session)
    provider = aws.connect("fixture", market="on-demand", region=None)
    assert observed == [{"profile_name": "fixture", "region_name": None}]
    return provider, calls, readers


def test_connect_optional_reader_is_lazy_cached_same_session_and_short_budget(clients, monkeypatch):
    provider, calls, readers = same_session_connect(monkeypatch, clients)
    assert [name for name, _ in calls] == ["ec2", "ssm"] and readers == []
    # Create the optional reader on first use and stub its native transport.
    original_factory = provider._root_reader_factory

    def reader():
        result = original_factory()
        stub = Stubber(result)
        for _ in range(2):
            stub.add_response("describe_volumes", {"Volumes": [native_volume()]}, {"VolumeIds": [VOLUME_ID]})
        stub.activate()
        return result

    provider._root_reader_factory = reader
    with Stubber(provider.ec2) as stub:
        for _ in range(2):
            stub.add_response(
                "describe_instances", {"Reservations": [{"Instances": [native_instance(root=True, state="running")]}]}
            )
        first = provider.read_server(INSTANCE_ID, START)
        second = provider.read_server(INSTANCE_ID, START)
        stub.assert_no_pending_responses()
    assert first.billing_dimensions["root-gb"] == second.billing_dimensions["root-gb"] == "600"
    assert len(readers) == 1 and len(calls) == 3
    config = readers[0].meta.config
    assert config.connect_timeout == config.read_timeout == 2
    assert config.retries == {"mode": "standard", "total_max_attempts": 1}
    assert calls[-1][1]["region_name"] == provider.ec2.meta.region_name == "eu-central-1"
    assert calls[0][1]["config"].connect_timeout == 10
    assert calls[0][1]["config"].read_timeout == 60
    # Botocore normalizes this shared Config in place on first real client
    # creation: four retries becomes five total requests. Earlier SDK use
    # must not change this test's verdict on the same effective budget.
    assert calls[0][1]["config"].retries in (
        {"mode": "standard", "max_attempts": 4},
        {"mode": "standard", "total_max_attempts": 5},
    )
    assert calls[1][1]["config"] is calls[0][1]["config"]


def test_no_optional_factory_does_not_use_long_timeout_basic_client(clients, monkeypatch):
    ec2, ssm, _ = clients
    provider = AwsProvider(ec2, ssm, market="on-demand")

    def forbidden(**_):
        raise AssertionError("optional read must not use normal long-retry client")

    monkeypatch.setattr(ec2, "describe_volumes", forbidden)
    with Stubber(ec2) as stub:
        stub.add_response(
            "describe_instances", {"Reservations": [{"Instances": [native_instance(root=True, state="running")]}]}
        )
        server = provider.read_server(INSTANCE_ID, START)
        stub.assert_no_pending_responses()
    assert server.status == "running" and server.billing_dimensions["region"] == "eu-central-1"
    assert "root-gb" not in server.billing_dimensions


# A real SDK/socket wall-clock budget belongs in the serial acceptance batch;
# its timing bounds and retry assertions remain unchanged.
@pytest.mark.serial
def test_actual_native_optional_timeout_returns_valid_basic_health_without_retry(clients, monkeypatch):
    release = threading.Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(self.path)
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            # Never answer: exercise botocore's REAL read timeout and retry budget.
            release.wait(10)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    provider, calls, readers = same_session_connect(
        monkeypatch, clients, endpoint=f"http://127.0.0.1:{server.server_port}"
    )
    try:
        with Stubber(provider.ec2) as stub:
            stub.add_response(
                "describe_instances", {"Reservations": [{"Instances": [native_instance(root=True, state="running")]}]}
            )
            before = time.monotonic()
            result = provider.read_server(INSTANCE_ID, START)
            elapsed = time.monotonic() - before
            stub.assert_no_pending_responses()
        assert requests == ["/"]  # total_max_attempts=1, no retries
        assert 1.5 <= elapsed < 6
        assert result.id == INSTANCE_ID and result.created_at == START and result.status == "running"
        assert result.billing_dimensions["region"] == "eu-central-1" and "root-gb" not in result.billing_dimensions
        assert len(readers) == 1
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        assert not thread.is_alive()
        for reader in readers:
            reader.close()


def test_actual_aws2_native_mixed_timestamp_precision_preserves_root_facts(clients):
    ec2, ssm, _ = clients
    provider = AwsProvider(ec2, ssm, market="on-demand", root_reader_factory=lambda: ec2)
    raw = {
        "InstanceId": "i-02958231599df024b",
        "LaunchTime": "2026-12-04T14:02:33+00:00",
        "RootDeviceType": "ebs",
        "RootDeviceName": "/dev/sda1",
        "BlockDeviceMappings": [
            {
                "DeviceName": "/dev/sda1",
                "Ebs": {
                    "AttachTime": "2026-12-04T14:02:34+00:00",
                    "DeleteOnTermination": True,
                    "Status": "attached",
                    "VolumeId": "vol-0d87c099295704688",
                    "EbsCardIndex": 0,
                },
            }
        ],
        "Placement": {
            "AvailabilityZoneId": "euc1-az3",
            "GroupName": "",
            "Tenancy": "default",
            "AvailabilityZone": "eu-central-1b",
        },
        "State": {"Code": 16, "Name": "running"},
        "PlatformDetails": "Linux/UNIX",
    }
    volume = {
        "VolumeId": "vol-0d87c099295704688",
        "VolumeType": "gp3",
        "Size": 600,
        "Iops": 6000,
        "Throughput": 500,
        "CreateTime": "2026-12-04T14:02:34.163000+00:00",
        "AvailabilityZone": "eu-central-1b",
        "Attachments": [
            {
                "DeleteOnTermination": True,
                "EbsCardIndex": 0,
                "VolumeId": "vol-0d87c099295704688",
                "InstanceId": "i-02958231599df024b",
                "Device": "/dev/sda1",
                "State": "attached",
                "AttachTime": "2026-12-04T14:02:34+00:00",
            }
        ],
        "State": "in-use",
    }
    raw["LaunchTime"] = datetime.fromisoformat(raw["LaunchTime"])
    raw["BlockDeviceMappings"][0]["Ebs"]["AttachTime"] = datetime.fromisoformat(
        raw["BlockDeviceMappings"][0]["Ebs"]["AttachTime"]
    )
    volume["CreateTime"] = datetime.fromisoformat(volume["CreateTime"])
    volume["Attachments"][0]["AttachTime"] = datetime.fromisoformat(volume["Attachments"][0]["AttachTime"])
    with Stubber(ec2) as stub:
        stub.add_response(
            "describe_instances", {"Reservations": [{"Instances": [raw]}]}, {"InstanceIds": [raw["InstanceId"]]}
        )
        stub.add_response("describe_volumes", {"Volumes": [volume]}, {"VolumeIds": [volume["VolumeId"]]})
        result = provider.read_server(raw["InstanceId"], raw["LaunchTime"])
        stub.assert_no_pending_responses()
    assert result.id == "i-02958231599df024b" and result.created_at == datetime(
        2026, 12, 4, 14, 2, 33, tzinfo=timezone.utc
    )
    assert result.billing_dimensions["root-volume-id"] == "vol-0d87c099295704688"
    assert result.billing_dimensions["root-created-at"] == "2026-12-04T14:02:34.163000+00:00"
    assert result.billing_dimensions["root-attached-at"] == "2026-12-04T14:02:34+00:00"
    assert {k: result.billing_dimensions[k] for k in ("root-type", "root-gb", "root-iops", "root-throughput")} == {
        "root-type": "gp3",
        "root-gb": "600",
        "root-iops": "6000",
        "root-throughput": "500",
    }
