"""The AWS EC2 adapter: `ports.CloudMutator` over boto3.

The only module that imports `boto3` or `botocore`
(tests/test_import_boundaries.py). Like the Hetzner adapter, it holds no
state between calls: every method reads or writes EC2 itself, because the
provider's listing is the fleet's only record of which temporary servers
exist (docs/architecture/fleet.md, "Sources of truth").

Every resource it creates carries `Project=cassini-fleet` and
`Owner=maintainer.mirin`, the pi-terraform convention, and the account's IAM
policy (pi-terraform `cassini_fleet_ec2.json`) refuses a create without the
Project tag and any later tag change that names it. Fleet labels
(`cassini.fleet`, `cassini.pool`, `cassini.busy-at`, `cassini.seen-at`) are
EC2 tags beside them.

A fleet image is an AMI of the account's own, and its EBS snapshots carry
the same tags (cassini-9rx5.16): the policy lets the fleet image only an
instance carrying Project, and deregister an image or delete a snapshot
only when it carries Project too. The bake's builder (cassini-9rx5.39)
launches on-demand from a launch template that stops on shutdown, so its
own power-off leaves a stopped instance to image; servers launch from one
that terminates.

Every user data goes to EC2 gzip-compressed (cassini-9rx5.39), and EC2's
16 KB limit counts the compressed bytes. cloud-init decompresses it:
cloud-init 24.4 (c9b9eef30252) sources/DataSourceEc2.py:561-568 reads the
user data and passes it through `util.maybe_b64decode` (util.py:151-164,
returned unchanged when it is not base64), and user_data.py:381 `bdata =
util.decomp_gzip(bdata, decode=False)` (util.py:400-413); its format
documentation, doc/rtd/explanation/format.rst:355-358: "Content found to be
gzip compressed will be uncompressed."

Every call below names what it relies on in botocore 1.44.9: the EC2 service
model `botocore/data/ec2/2016-11-15/service-2.json.gz` (quoted as "ec2
model", with the shape or member), the SSM model likewise, or botocore's own
source. EC2 error codes are not in the model; the model points to the EC2
API reference's "Error codes" page for them (`CreateFleetError.ErrorCode`).
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import re
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from cassini.fleet.billing import Charge, Resource, money, seconds
from cassini.fleet.domain import CloudServer, ServerRequest
from cassini.fleet.phases import Reported
from cassini.fleet.ports import (
    CloudImage,
    Condemned,
    Gone,
    OutOfCapacity,
    ParameterAbsent,
    ProviderError,
    Termination,
    condemned_id,
    newest,
)

if TYPE_CHECKING:
    # The per-service boto3 stubs (mypy-boto3-ec2, mypy-boto3-ssm, the
    # types-boto3 family, cassini-2i57.18): imported only under
    # TYPE_CHECKING, so no runtime path needs them, and mypy checks every
    # EC2 and SSM call this module makes against this botocore version's
    # service model. botocore itself ships no annotations; connect() builds
    # the clients, and its Session is untyped, so that is where the untyped
    # world meets the typed one.
    from mypy_boto3_ec2 import EC2Client
    from mypy_boto3_ec2.literals import ResourceTypeType, ShutdownBehaviorType
    from mypy_boto3_ec2.type_defs import (
        FilterTypeDef,
        IpPermissionTypeDef,
        RequestLaunchTemplateDataTypeDef,
        TagSpecificationTypeDef,
        TagTypeDef,
    )
    from mypy_boto3_ssm import SSMClient

# The tags the IAM policy and the pi-terraform convention require on every
# resource the fleet creates. Neither is a fleet label: set_labels never
# writes them, and the policy's KeepTheProjectTag statement refuses any
# CreateTags or DeleteTags naming Project outside a create.
_REQUIRED_TAGS = {"Project": "cassini-fleet", "Owner": "maintainer.mirin"}
# The server's name: EC2 has no name field, and the console shows this tag.
_NAME_TAG = "Name"
# Tags that are the account's bookkeeping, not fleet labels. `aws:` tags are
# EC2's own (an instance launched by a fleet carries `aws:ec2:fleet-id`) and
# cannot be written at all.
_RESERVED_TAGS = frozenset({*_REQUIRED_TAGS, _NAME_TAG})
_AWS_TAG_PREFIX = "aws:"

# The one security group, in the default VPC. Its only inbound rule is the
# UDP port Tailscale makes direct connections on (cassini-9rx5.11): nothing
# else, TCP included, reaches a fleet server from outside the tailnet.
_SECURITY_GROUP = "cassini-fleet"
_TAILSCALE_UDP_PORT = 41641
_ANYWHERE = "0.0.0.0/0"
# The instance profile every server launches with: pi-terraform
# aws-cassini-fleet/server-role.tf, the one role the user's policy may pass
# to EC2 (PassOnlyTheServerRoleToEc2).
_INSTANCE_PROFILE = "cassini-fleet-server"

# EC2's instance states, each in the row of the fleet's provider mapping it
# belongs to (docs/architecture/fleet-state.md, "Provider mapping",
# cassini-2i57.23): this adapter's one table, and every state the ec2 model
# lists, DescribeInstances `instance-state-name - The state of the instance
# (pending | running | shutting-down | terminated | stopping | stopped)`. A
# state with no entry, one a later EC2 adds, is unknown. `stopping` has no
# row on the page: unknown. A terminated instance stays listed for a while
# ("Recently terminated instances might appear in the returned results"),
# and that listing is the one positive witness that it is gone, so the
# listing keeps it (the page's AWS `gone` row); the inventory reads no
# machine there.
_STATES = {
    "pending": Reported.BOOTING,
    "running": Reported.ACTIVE,
    "shutting-down": Reported.DELETING,
    "terminated": Reported.GONE,
    "stopping": Reported.UNKNOWN,
    "stopped": Reported.OFF,
}
# The states a server may hold its name in: every one but terminated, which
# frees the name (_refuse_a_name_already_live).
_LIVE_STATES = tuple(state for state, row in _STATES.items() if row is not Reported.GONE)
# ec2 model StateReason.Message: `Server.SpotInstanceShutdown: The instance
# was stopped because the number of Spot requests ... exceeded available
# capacity` and `Server.SpotInstanceTermination: The instance was terminated
# because ...`. AWS took the capacity back; the server did not fail: the
# reclaim witness beside the state's own row (CloudServer.reclaimed), which
# outranks it (phases.observed).
_SPOT_RECLAIMED = frozenset({"Server.SpotInstanceTermination", "Server.SpotInstanceShutdown"})
# Why an instance stopped (cassini-9rx5.39), ec2 model StateReason.Message:
# `Client.InstanceInitiatedShutdown: The instance was shut down from the
# operating system of the instance`. Every stopped instance is off, and only
# this stop is off by itself (CloudServer.self_off): the bake's builder
# powers itself off once its seal checked itself, and anything else that
# stops it (`Client.UserInitiatedShutdown: The instance was shut down using
# the Amazon EC2 API`, `Server.ScheduledStop`, an internal error, or no
# reason given) leaves a disk nobody vouched for.
_INSTANCE_INITIATED_SHUTDOWN = "Client.InstanceInitiatedShutdown"
# ec2 model ShutdownBehavior, `stop | terminate`: what an instance does when
# its own operating system shuts it down (RequestLaunchTemplateData
# .InstanceInitiatedShutdownBehavior).
_SERVER_SHUTDOWN: ShutdownBehaviorType = "terminate"
_BUILDER_SHUTDOWN: ShutdownBehaviorType = "stop"
# A builder is on-demand whatever the pool's market: it must stop and stay
# stopped until it is imaged, not be taken back as spot capacity.
_BUILDER_MARKET = "on-demand"

# The CreateFleet errors that mean "no capacity for this pair", the only
# ones that make a refused create OutOfCapacity. InsufficientInstanceCapacity
# is attested in the ec2 model (StateReason.Message,
# `Server.InsufficientInstanceCapacity: There was insufficient capacity
# available to satisfy the launch request`); UnfulfillableCapacity is EC2
# Fleet's own word for it in the EC2 API error codes reference. A quota
# (MaxSpotInstanceCountExceeded, VcpuLimitExceeded) is not stock: like
# Hetzner's quota errors it is a ProviderError, which pool order
# (cassini-9rx5.18) moves past as well.
_CAPACITY_CODES = frozenset({"InsufficientInstanceCapacity", "UnfulfillableCapacity"})
# ec2 model DescribeInstances: "If you specify an instance ID that is not
# valid, an instance that doesn't exist, or an instance that you do not own,
# an error (InvalidInstanceID.NotFound) is returned."
_INSTANCE_NOT_FOUND = "InvalidInstanceID.NotFound"
# The rows of an instance whose termination is under way or done: what
# DescribeInstances must list for a terminate that answered NotFound to
# count as done (cassini-2i57.9).
_GOING = frozenset({Reported.DELETING, Reported.GONE})
# How old an instance must be for NotFound by id to witness that it is gone:
# EC2's eventual consistency affects an id just created (docs/architecture/
# fleet-state.md, "Provider mapping", the AWS witness by id).
_NOT_FOUND_WITNESS = timedelta(hours=1)
_GROUP_TAKEN = "InvalidGroup.Duplicate"
_TEMPLATE_TAKEN = "InvalidLaunchTemplateName.AlreadyExistsException"
# ec2 model FleetLaunchTemplateSpecificationRequest.LaunchTemplateSpecificationUserData:
# "User data is limited to 16 KB, in raw form, before it is base64-encoded."
# The raw form is what is sent: the gzip-compressed cloud-init.
_USER_DATA_LIMIT = 16 * 1024
_INSTANCE_ID = re.compile(r"i-[0-9a-f]{8,17}")
_IMAGE_ID = re.compile(r"ami-[0-9a-f]{8,17}")
# ec2 model ImageState: `available` is the one a server can boot from;
# `deregistered` is an image already deleted, which DescribeImages still
# shows for a while ("Recently deregistered images appear in the returned
# results for a short interval").
_IMAGE_AVAILABLE = "available"
_IMAGE_DEREGISTERED = "deregistered"
# The states of an image EC2 gave up writing, which will never be available
# (cassini-9rx5.20). botocore 1.44.9 data/ec2/2016-11-15/service-2.json,
# shape ImageState: `"enum":["pending", "available", "invalid",
# "deregistered", "transient", "failed", "error", "disabled"]`. The model's
# own ImageAvailable waiter (waiters-2.json) stops as a failure on
# `"expected": "failed"`. `pending` is the one state still being written,
# the only one the fleet ages out (cassini-2i57.27); `transient` and
# `disabled` (an operator disabled the image), and any state this version
# does not know, are neither written nor failed, so they are kept.
_IMAGE_FAILED = frozenset({"failed", "invalid", "error"})
_IMAGE_PENDING = "pending"
# ec2 model CreateImageRequest.Name: "Constraints: 3-128 alphanumeric
# characters, parentheses (()), square brackets ([]), spaces ( ), periods
# (.), slashes (/), dashes (-), single quotes ('), at-signs (@), or
# underscores(_)". Anything else in a description becomes a dash.
_NOT_IN_AN_IMAGE_NAME = re.compile(r"[^A-Za-z0-9()\[\] ./'@_-]")
_IMAGE_NAME_MAX = 128
# How an AMI name carries the moment it was taken, in UTC.
_IMAGE_STAMP = "%Y%m%dT%H%M%SZ"
# The EC2 API reference's "Error codes" page, as for the instance codes
# above: an AMI id that does not exist, or no longer does.
_IMAGE_GONE = frozenset({"InvalidAMIID.NotFound", "InvalidAMIID.Unavailable"})
# ec2 model DeleteSnapshotReturnCode.ReturnCode: `success` - "The snapshot
# was successfully deleted", and `skipped` - "not deleted because it's
# associated with other AMIs", which that image's own deletion removes.
# Every other code leaves a billed snapshot behind.
_SNAPSHOT_GONE = frozenset({"success", "skipped"})
_MARKETS = ("spot", "on-demand")
# Optional billing enrichment is one bounded SDK call per instance reading,
# never one call per listed machine. Missing metadata stays unpriced.
_ROOT_VOLUME_WITNESS_LIMIT = 100

# Seconds. botocore's defaults are 60 for both (botocore/config.py,
# `connect_timeout` and `read_timeout`); a connection that takes more than 10
# seconds to open is not coming. `standard` retry mode retries throttling and
# transient errors with backoff, `max_attempts` counting retries only
# (botocore/config.py `retries`).
_CLIENT_CONFIG = Config(connect_timeout=10, read_timeout=60, retries={"mode": "standard", "max_attempts": 4})
# Billing enrichment must not inherit the mutation client's long retry budget.
# No retries: a slow volume read leaves its component explicitly unpriced.
_ROOT_VOLUME_CONFIG = Config(connect_timeout=2, read_timeout=2, retries={"mode": "standard", "total_max_attempts": 1})


@contextmanager
def _calling(what: str) -> Iterator[None]:
    """Turn whatever botocore raises into a ProviderError that names the call.

    An error answer is `ClientError(error_response, operation_name)`, whose
    message carries the code and AWS's message (botocore/exceptions.py,
    `ClientError.MSG_TEMPLATE`). Everything else botocore raises, transport
    failures and missing credentials included, is a `BotoCoreError`.
    """
    try:
        yield
    except (ClientError, BotoCoreError) as exc:
        raise ProviderError(f"{what}: {exc}") from exc


def _code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _tag_list(tags: Mapping[str, str]) -> list[TagTypeDef]:
    return [{"Key": key, "Value": value} for key, value in tags.items()]


def _tag_specs(tags: Mapping[str, str], *resource_types: ResourceTypeType) -> list[TagSpecificationTypeDef]:
    """ec2 model TagSpecification: `ResourceType` and `Tags`, one entry per
    type the create makes."""
    return [{"ResourceType": rt, "Tags": _tag_list(tags)} for rt in resource_types]


def _tags_of(item: Mapping[str, Any]) -> dict[str, str]:
    return {t["Key"]: t.get("Value", "") for t in item.get("Tags") or ()}


def _labels(tags: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in tags.items() if k not in _RESERVED_TAGS and not k.startswith(_AWS_TAG_PREFIX)}


def _instance_id(server_id: str) -> str:
    if not _INSTANCE_ID.fullmatch(server_id):
        raise ProviderError(f"{server_id!r} is not an EC2 instance id")
    return server_id


def _filter(name: str, *values: str) -> FilterTypeDef:
    """ec2 model Filter: `Name` and `Values`."""
    return {"Name": name, "Values": list(values)}


def _cloud_server(
    instance: Mapping[str, Any], *, region: str | None = None, root: Mapping[str, str] | None = None
) -> CloudServer:
    """An EC2 instance (ec2 model `Instance`) in the fleet's terms.

    `LaunchTime` is a `timestamp` member, which botocore's response parser
    turns into a tz-aware datetime (botocore/parsers.py
    `DEFAULT_TIMESTAMP_PARSER = parse_timestamp`). EC2 prices are dollars
    from the Pricing API, not in the instance, so no hourly price.

    `status` is EC2's state name as EC2 gave it, and `reported` its row
    (_STATES). The StateReason gives the two witnesses: a spot reclaim, and
    a stop the instance's own operating system made (cassini-2i57.23).
    """
    launched = instance.get("LaunchTime")
    if not isinstance(launched, datetime) or launched.tzinfo is None:
        raise ProviderError(f"instance {instance.get('InstanceId')} has no launch time in EC2's answer")
    tags = _tags_of(instance)
    reason = (instance.get("StateReason") or {}).get("Code")
    state = str((instance.get("State") or {}).get("Name", ""))
    reported = _STATES.get(state, Reported.UNKNOWN)
    return CloudServer(
        id=str(instance["InstanceId"]),
        name=tags.get(_NAME_TAG, ""),
        server_type=str(instance.get("InstanceType", "")),
        location=str((instance.get("Placement") or {}).get("AvailabilityZone", "")),
        status=state,
        created_at=launched.astimezone(timezone.utc),
        labels=_labels(tags),
        ipv4=instance.get("PublicIpAddress"),
        reported=reported,
        reclaimed=reason in _SPOT_RECLAIMED,
        self_off=reported is Reported.OFF and reason == _INSTANCE_INITIATED_SHUTDOWN,
        billing_dimensions={
            **{"market": "spot" if instance.get("InstanceLifecycle") == "spot" else "on-demand"},
            **{
                key: tags["cassini.billing-" + key]
                for key in ("root-type", "root-gb", "root-iops", "root-throughput", "region")
                if "cassini.billing-" + key in tags and (root is None or not key.startswith("root-"))
            },
            **({"region": region} if region else {}),
            **(root or {}),
            **_billing_evidence(instance, reported),
        },
    )


def _root_mapping(instance: Mapping[str, Any]) -> tuple[str, str, Mapping[str, Any]] | None:
    device = instance.get("RootDeviceName")
    mappings = instance.get("BlockDeviceMappings") or ()
    if (
        instance.get("RootDeviceType") != "ebs"
        or not isinstance(device, str)
        or not isinstance(mappings, (list, tuple))
    ):
        return None
    roots = [item for item in mappings if isinstance(item, Mapping) and item.get("DeviceName") == device]
    if len(roots) != 1 or not isinstance(roots[0].get("Ebs"), Mapping):
        return None
    ebs = roots[0]["Ebs"]
    identity = ebs.get("VolumeId")
    return (identity, device, ebs) if isinstance(identity, str) and identity.startswith("vol-") else None


def _root_dimensions(
    instance: Mapping[str, Any], volumes: Mapping[str, Mapping[str, Any]], *, az_configuration_known: bool = False
) -> dict[str, str]:
    root = _root_mapping(instance)
    if root is None:
        return {}
    identity, device, ebs = root
    volume = volumes.get(identity)
    if volume is None or volume.get("VolumeId") != identity:
        return {}
    attachments = volume.get("Attachments") or ()
    if not isinstance(attachments, (list, tuple)) or len(attachments) != 1 or not isinstance(attachments[0], Mapping):
        return {}
    attached = attachments[0]
    if attached.get("InstanceId") != instance.get("InstanceId") or attached.get("Device") != device:
        return {}
    created, at = volume.get("CreateTime"), attached.get("AttachTime")
    if not isinstance(created, datetime) or created.tzinfo is None or not isinstance(at, datetime) or at.tzinfo is None:
        return {}
    # Native creation and attachment clocks can have different precision.
    # Preserve both verbatim; identity and the two attachment witnesses bind
    # this root, rather than an ordering inferred between unrelated fields.
    if ebs.get("AttachTime") is not None and ebs["AttachTime"] != at:
        return {}
    result = {"root-volume-id": identity, "root-created-at": created.isoformat(), "root-attached-at": at.isoformat()}
    # The SDK model must know the field: older models silently drop it even
    # for Multi-AZ responses. AWS returns this field only for Multi-AZ volumes.
    if az_configuration_known:
        if "MultiAvailabilityZoneConfiguration" not in volume:
            result["root-az-configuration"] = "single-az"
        else:
            configuration = volume["MultiAvailabilityZoneConfiguration"]
            if isinstance(configuration, Mapping) and configuration.get("ConfigurationType") == "multi-az-1":
                result["root-az-configuration"] = "multi-az-1"
    if isinstance(volume.get("VolumeType"), str):
        result["root-type"] = volume["VolumeType"]
    for field, key in (("Size", "root-gb"), ("Iops", "root-iops"), ("Throughput", "root-throughput")):
        value = volume.get(field)
        if type(value) is int and value > 0:
            result[key] = str(value)
    return result


def _billing_evidence(instance: Mapping[str, Any], reported: Reported) -> dict[str, str]:
    """Positive provider facts, not defaults inferred from our launch request.

    Instance.PlatformDetails/StateReason/StateTransitionReason are optional.
    Only the current stopped/terminated state can supply a terminal clock;
    an old shutdown reason on a running instance is not a new stop witness.
    The parent retains an earlier witnessed compute stop across termination.
    """
    dims = {"created-at-basis": "provider-launch-time"}
    if instance.get("PlatformDetails"):
        dims["product"] = str(instance["PlatformDetails"])
    if reported not in (Reported.OFF, Reported.GONE):
        return dims
    code = (instance.get("StateReason") or {}).get("Code")
    if code in _SPOT_RECLAIMED:
        dims["interruption-cause"] = "provider"
    elif code in {"Client.UserInitiatedShutdown", "Client.InstanceInitiatedShutdown"}:
        dims["interruption-cause"] = "user"
    reason = str(instance.get("StateTransitionReason") or "")
    match = re.search(r"\((\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) GMT\)", reason)
    if match:
        try:
            ended = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
        else:
            launched = instance.get("LaunchTime")
            if isinstance(launched, datetime) and launched.tzinfo is not None and ended > launched:
                dims["compute-ended-at"] = ended.isoformat()
                if reported is Reported.GONE:
                    dims["resource-ended-at"] = ended.isoformat()
                return dims
    dims["compute-lifetime-uncertain"] = "terminal state without a positive provider clock"
    return dims


def _cloud_image(image: Mapping[str, Any]) -> CloudImage:
    """An AMI (ec2 model `Image`) in the fleet's terms. `CreationDate` is a
    String member ("The date and time the image was created"), ISO 8601
    with a `Z`, so botocore leaves it a string."""
    raw = str(image.get("CreationDate") or "")
    try:
        created = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise ProviderError(f"image {image.get('ImageId')} has no readable creation time in EC2's answer") from None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return CloudImage(
        id=str(image["ImageId"]),
        description=str(image.get("Description") or ""),
        created_at=created.astimezone(timezone.utc),
        labels=_labels(_tags_of(image)),
        ready=image.get("State") == _IMAGE_AVAILABLE,
        failed=image.get("State") in _IMAGE_FAILED,
        writing=image.get("State") == _IMAGE_PENDING,
    )


def _image_name(description: str, instance_id: str, taken: datetime) -> str:
    """An AMI name for an image of `instance_id` described `description`:
    the characters EC2 allows, at most as many as it allows, ending with the
    moment it was taken and the instance. EC2 refuses a second image of a
    name in use, and every bake of a pool describes its image alike
    (cassini-9rx5.39), so the description alone is no name; one instance is
    imaged once a second at most. A long description is cut, never the
    suffix."""
    suffix = f" {taken.astimezone(timezone.utc).strftime(_IMAGE_STAMP)} {instance_id}"
    head = _NOT_IN_AN_IMAGE_NAME.sub("-", description.strip())[: _IMAGE_NAME_MAX - len(suffix)]
    if not head:
        raise ProviderError(f"image description {description!r} makes no AMI name")
    return head + suffix


def _compressed(user_data: str) -> bytes:
    """The cloud-init as EC2 receives it: gzip-compressed, which cloud-init
    decompresses (module docstring). `mtime=0`, so the same text is the same
    bytes."""
    return gzip.compress(user_data.encode(), compresslevel=9, mtime=0)


def _image_id(image_id: str) -> str:
    if not _IMAGE_ID.fullmatch(image_id):
        raise ProviderError(f"{image_id!r} is not an AMI id")
    return image_id


def _selector_filters(label_selector: str) -> list[FilterTypeDef]:
    """The selector's `k=v` terms as `tag:k` filters (ec2 model
    DescribeInstances `tag:<key> - The key/value combination of a tag
    assigned to the resource`). EC2 filters match values, so Hetzner's `!=`,
    `k`, and `!k` forms have no faithful translation and are refused."""
    filters = []
    for term in filter(None, (t.strip() for t in label_selector.split(","))):
        key, sep, value = term.partition("=")
        if not sep or not key or key.endswith("!") or key.startswith("!"):
            raise ProviderError(f"label selector {label_selector!r}: EC2 filters only `key=value` terms, not {term!r}")
        filters.append(_filter(f"tag:{key}", value))
    return filters


class AwsProvider:
    """`CloudMutator` over one EC2 client and one SSM client, in one market.

    `market` is the pool's: `spot` for the cheap pool, `on-demand` for the
    last resort. The root volume is the pool's too. Neither is in a
    ServerRequest yet; cassini-9rx5.18 builds one provider per [[pool]].
    """

    def __init__(
        self,
        ec2: EC2Client,
        ssm: SSMClient,
        *,
        market: str,
        root_volume_gb: int = 600,
        root_throughput_mibps: int = 500,
        root_iops: int = 6000,
        pricing: Any = None,
        pricing_factory: Callable[[], Any] | None = None,
        root_reader_factory: Callable[[], EC2Client] | None = None,
        termination_clock: Callable[[], datetime] | None = None,
    ) -> None:
        if market not in _MARKETS:
            raise ValueError(f"market must be one of {_MARKETS}, not {market!r}")
        # The clients themselves, public so a caller can see the region and
        # credentials they were built with.
        self.ec2 = ec2
        self.ssm = ssm
        self._market = market
        self._root_volume_gb = root_volume_gb
        self._root_throughput = root_throughput_mibps
        self._root_iops = root_iops
        self._pricing = pricing
        self._pricing_factory = pricing_factory
        self._root_reader_factory = root_reader_factory
        self._termination_clock = termination_clock or (lambda: datetime.now(timezone.utc))
        self._root_reader: EC2Client | None = None

    def price_server(self, resource: Resource) -> tuple[Charge, ...]:
        """Catalogue net USD. Spot pages include the effective predecessor.

        Price List terms must cover the whole historical period; a current
        rate whose effectiveDate is later is not a historical witness.
        No Cost Explorer call is part of pricing or reporting.
        """
        self._pricing_requests_remaining = 8
        if resource.ended_at is None or resource.ended_at <= resource.started_at:
            raise ProviderError("pricing requires a closed positive server lifetime")
        if not resource.server_type or not resource.location:
            raise ProviderError("historical type or availability zone is missing")
        dimensions = resource.dimensions
        market = dimensions.get("market")
        if market not in {"spot", "on-demand"}:
            raise ProviderError("historical purchase market is missing")
        try:
            compute_resource = resource
            compute_end = resource.ended_at
            compute: tuple[Charge, ...]
            ended_compute = dimensions.get("compute-ended-at")
            if ended_compute:
                compute_end = datetime.fromisoformat(ended_compute)
                compute_resource = replace(resource, ended_at=compute_end)
                if compute_end <= resource.started_at or compute_end > resource.ended_at:
                    raise ProviderError("provider compute stop is outside the resource lifetime")
            uncertain = dimensions.get("compute-lifetime-uncertain")
            if dimensions.get("product") != "Linux/UNIX":
                uncertain = "actual Linux/UNIX product is not established"
            elif dimensions.get("created-at-basis") != "provider-launch-time":
                uncertain = "provider launch clock is not established"
            elif resource.kind == "builder" and not ended_compute:
                uncertain = "builder shutdown clock unavailable"
            elif market == "spot" and (
                not ended_compute or dimensions.get("interruption-cause") not in {"user", "provider"}
            ):
                uncertain = "Spot interruption cause or positive compute end is not established"
            if uncertain:
                compute = (
                    Charge(
                        resource.key,
                        "compute",
                        resource.started_at,
                        resource.ended_at,
                        None,
                        "USD",
                        "compute-interval-unknown",
                        (),
                        uncertain,
                    ),
                )
            elif (
                market == "spot"
                and dimensions["interruption-cause"] == "provider"
                and seconds(resource.started_at, compute_end) < 3600
            ):
                # AWS's first *instance* hour exemption requires positive
                # product, provider-cause and launch/stop clocks, all above.
                compute = (
                    Charge(
                        resource.key,
                        "compute",
                        resource.started_at,
                        compute_end,
                        Decimal(0),
                        "USD",
                        "spot-provider-interruption-first-instance-hour",
                        (),
                        provenance="EC2 Linux/UNIX provider interruption and provider launch/stop clocks",
                    ),
                )
            elif market == "spot":
                compute = self._spot_charges(compute_resource)
            else:
                rate, source = self._catalogue_rate(
                    resource,
                    "Hrs",
                    {
                        "instanceType": resource.server_type,
                        "operatingSystem": "Linux",
                        "tenancy": "Shared",
                        "preInstalledSw": "NA",
                        "capacitystatus": "Used",
                        "operation": "RunInstances",
                    },
                )
                billed = max(Decimal(60), seconds(compute_resource.started_at, compute_end))
                compute = (
                    Charge(
                        resource.key,
                        "compute",
                        resource.started_at,
                        compute_resource.ended_at,
                        money(rate * billed / 3600),
                        "USD",
                        "per-second-minimum-60",
                        (("hourly", str(rate)),),
                        provenance=source,
                    ),
                )
            if ended_compute and not uncertain and compute_end < resource.ended_at:
                compute = (
                    *compute,
                    Charge(
                        resource.key,
                        "compute",
                        compute_end,
                        resource.ended_at,
                        Decimal(0),
                        "USD",
                        "stopped-no-compute-charge",
                        (),
                        provenance="EC2 StateTransitionReason stopped witness",
                    ),
                )
            return (*compute, *self._root_charges(resource))
        except (BotoCoreError, ClientError, KeyError, ValueError, TypeError, InvalidOperation) as exc:
            raise ProviderError(f"AWS pricing {resource.server_id}: {exc}") from exc

    def _spot_charges(self, resource: Resource) -> tuple[Charge, ...]:
        assert resource.ended_at is not None
        request: dict[str, Any] = {
            "InstanceTypes": [resource.server_type],
            "AvailabilityZone": resource.location,
            "ProductDescriptions": ["Linux/UNIX"],
            "StartTime": resource.started_at.replace(minute=0, second=0, microsecond=0),
            "EndTime": resource.ended_at,
        }
        records = []
        seen_tokens = set()
        for _ in range(1000):
            self._pricing_request()
            response = self.ec2.describe_spot_price_history(**request)
            records.extend(response.get("SpotPriceHistory", ()))
            token = response.get("NextToken")
            if not token:
                break
            if token in seen_tokens:
                raise ProviderError("repeated AWS spot pricing pagination token")
            seen_tokens.add(token)
            request["NextToken"] = token
        else:
            raise ProviderError("AWS spot history exceeded page bound")
        rates: dict[datetime, Decimal] = {}
        for record in records:
            if (
                record.get("InstanceType") != resource.server_type
                or record.get("AvailabilityZone") != resource.location
                or record.get("ProductDescription") != "Linux/UNIX"
            ):
                raise ProviderError("spot history returned a different product or zone")
            at, rate = record["Timestamp"], Decimal(record["SpotPrice"])
            if not rate.is_finite() or rate < 0 or at.tzinfo is None:
                raise ProviderError("invalid spot price history")
            if at in rates and rates[at] != rate:
                raise ProviderError("conflicting spot price history")
            rates[at] = rate
        # EC2 FAQ: the rate effective at each UTC hour applies to usage
        # during that hour. Intra-hour history changes apply next hour; even
        # a mid-hour launch needs the predecessor of the UTC boundary.
        start = resource.started_at
        windows: list[tuple[datetime, datetime, Decimal]] = []
        while start < resource.ended_at:
            hour = start.replace(minute=0, second=0, microsecond=0)
            prior = [at for at in rates if at <= hour]
            if not prior:
                raise ProviderError("spot history has no effective price at UTC hour (90-day horizon)")
            rate = rates[max(prior)]
            end = min(hour + timedelta(hours=1), resource.ended_at)
            if windows and windows[-1][2] == rate:
                windows[-1] = (windows[-1][0], end, rate)
            else:
                windows.append((start, end, rate))
            start = end
        out = []
        for start, end, rate in windows:
            duration = seconds(start, end)
            if end == resource.ended_at:
                duration += max(Decimal(0), 60 - seconds(resource.started_at, resource.ended_at))
            out.append(
                Charge(
                    resource.key,
                    "compute",
                    start,
                    end,
                    money(rate * duration / 3600),
                    "USD",
                    "spot-history-utc-hour-per-second-minimum-60",
                    (("hourly", str(rate)),),
                    provenance="EC2 DescribeSpotPriceHistory/Linux/UNIX; EC2 FAQ UTC-hour rate",
                ),
            )
        return tuple(out)

    def _catalogue_rate(self, resource: Resource, unit: str, attributes: dict[str, str]) -> tuple[Decimal, str]:
        if self._pricing is None:
            if self._pricing_factory is None:
                raise ProviderError("AWS Price List client is not available")
            self._pricing = self._pricing_factory()
        region = resource.dimensions.get("region")
        if not region:
            raise ProviderError("historical billing region is missing")
        filters = [
            {"Type": "TERM_MATCH", "Field": field, "Value": value}
            for field, value in {"regionCode": region, **attributes}.items()
        ]
        request: dict[str, Any] = {"ServiceCode": "AmazonEC2", "Filters": filters, "MaxResults": 100}
        found: set[tuple[Decimal, str]] = set()
        seen = set()
        for _ in range(100):
            self._pricing_request()
            response = self._pricing.get_products(**request)
            for encoded in response.get("PriceList", ()):
                product = json.loads(encoded)
                actual = product["product"]["attributes"]
                if any(
                    (product["product"].get(field) if field == "productFamily" else actual.get(field)) != value
                    for field, value in {"regionCode": region, **attributes}.items()
                ):
                    raise ProviderError("Price List returned a different product")
                for term in product.get("terms", {}).get("OnDemand", {}).values():
                    effective = datetime.fromisoformat(term["effectiveDate"].replace("Z", "+00:00"))
                    if effective > resource.started_at:
                        continue
                    for dimension in term.get("priceDimensions", {}).values():
                        if (
                            dimension.get("unit") != unit
                            or dimension.get("beginRange") != "0"
                            or dimension.get("endRange") != "Inf"
                        ):
                            continue
                        rate = Decimal(dimension["pricePerUnit"]["USD"])
                        if rate.is_finite() and rate >= 0:
                            found.add((rate, str(product["product"]["sku"]) + "/" + term["effectiveDate"]))
            token = response.get("NextToken")
            if not token:
                break
            if token in seen:
                raise ProviderError("repeated Price List pagination token")
            seen.add(token)
            request["NextToken"] = token
        else:
            raise ProviderError("Price List exceeded page bound")
        if len(found) != 1:
            raise ProviderError(f"no unique historical Price List {unit} term covering launch: {len(found)} matches")
        rate, source = next(iter(found))
        return rate, "AWS Price List GetProducts/" + source

    def _pricing_request(self) -> None:
        if self._pricing_requests_remaining <= 0:
            raise ProviderError("pricing exceeded eight SDK requests; retry later")
        self._pricing_requests_remaining -= 1

    def _root_charges(self, resource: Resource) -> tuple[Charge, ...]:
        assert resource.ended_at is not None
        dims = resource.dimensions
        try:
            configuration = dims.get("root-az-configuration")
            if configuration not in {"single-az", "multi-az-1"}:
                raise ValueError("actual root EBS availability configuration is not established")
            if dims.get("root-type") != "gp3":
                raise ValueError("actual gp3 root volume type is not established")
            values = [dims[key] for key in ("root-gb", "root-iops", "root-throughput")]
            if not all(value.isascii() and value.isdigit() and len(value) <= 6 for value in values):
                raise ValueError("gp3 dimensions must be finite positive integers")
            gb, iops, throughput = (int(value) for value in values)
            # Regional gp3:1–65536GiB,3000–80000IOPS,125–2000MiB/s;
            # included baseline is available even on a1GiB volume.
            if not (
                1 <= gb <= 65536
                and 3000 <= iops <= min(80000, max(3000, gb * 500))
                and 125 <= throughput <= min(2000, iops // 4)
            ):
                raise ValueError("gp3 physical dimensions exceed provider bounds")
        except (KeyError, ValueError) as exc:
            return (
                Charge(
                    resource.key,
                    "root-storage",
                    resource.started_at,
                    resource.ended_at,
                    None,
                    "USD",
                    "gp3-storage",
                    (),
                    f"invalid or missing historical gp3 physical dimensions: {exc}",
                ),
            )
        duration = max(Decimal(60), seconds(resource.started_at, resource.ended_at))
        components = (
            ("root-storage", Decimal(gb), "GB-Mo", {"volumeApiName": "gp3", "productFamily": "Storage"}),
            ("root-iops", Decimal(iops - 3000), "IOPS-Mo", {"group": "EBS IOPS", "volumeApiName": "gp3"}),
            (
                "root-throughput",
                Decimal(throughput - 125),
                "GiBps-mo",
                {"group": "EBS Throughput", "volumeApiName": "gp3"},
            ),
        )
        out = []
        for component, quantity, unit, attributes in components:
            if quantity == 0:
                continue
            try:
                rate, source = self._catalogue_rate(resource, unit, {"ebsAzConfiguration": configuration, **attributes})
                # Price List throughput unit is GiB/s-month; provision is MiB/s.
                if component == "root-throughput":
                    quantity /= 1024
                out.append(
                    Charge(
                        resource.key,
                        component,
                        resource.started_at,
                        resource.ended_at,
                        money(rate * quantity * duration / (30 * 86400)),
                        "USD",
                        "ebs-gp3-30day-month-minimum60",
                        ((unit, str(rate)),),
                        provenance=source,
                    )
                )
            except ProviderError as exc:
                out.append(
                    Charge(
                        resource.key,
                        component,
                        resource.started_at,
                        resource.ended_at,
                        None,
                        "USD",
                        "ebs-gp3",
                        (),
                        str(exc),
                    )
                )
        return tuple(out)

    # --- CloudMutator -------------------------------------------------------

    def _map_servers(self, instances: Sequence[Mapping[str, Any]]) -> list[CloudServer]:
        roots = [_root_mapping(instance) for instance in instances]
        identities = sorted({root[0] for root in roots if root is not None})[:_ROOT_VOLUME_WITNESS_LIMIT]
        volumes: dict[str, Mapping[str, Any]] = {}
        az_configuration_known = False
        # Never fall back to the long-retry mutation client. connect() supplies
        # a lazy reader from the same Session with its own short SDK budget.
        if identities and self._root_reader_factory is not None:
            try:
                if self._root_reader is None:
                    self._root_reader = self._root_reader_factory()
                configuration_model = self._root_reader.meta.service_model.shape_for("Volume").members.get(
                    "MultiAvailabilityZoneConfiguration"
                )
                az_configuration_known = (
                    configuration_model is not None
                    and {"ConfigurationType", "StandbyAvailabilityZones"} <= configuration_model.members.keys()
                )
                reply = self._root_reader.describe_volumes(VolumeIds=identities)
                rows = reply.get("Volumes", ())
                if isinstance(rows, (list, tuple)):
                    for row in rows:
                        if isinstance(row, Mapping) and row.get("VolumeId") in identities:
                            identity = row["VolumeId"]
                            if identity in volumes:
                                volumes = {}
                                break
                            volumes[identity] = row
            except (BotoCoreError, ClientError, AttributeError, KeyError, TypeError, ValueError, OSError):
                # Optional physical storage evidence cannot turn a valid
                # instance reading into a failed status/reaper observation.
                # Pricing reports the missing root component explicitly.
                pass
        return [
            _cloud_server(
                instance,
                region=self.ec2.meta.region_name,
                root=_root_dimensions(instance, volumes, az_configuration_known=az_configuration_known),
            )
            for instance in instances
        ]

    def list_servers(self, label_selector: str) -> list[CloudServer]:
        """Every fleet instance in every state of _STATES, terminated ones
        included: listed as gone, the witness the fleet reads them by
        (cassini-2i57.23)."""
        filters = [
            _filter("tag:Project", _REQUIRED_TAGS["Project"]),
            *_selector_filters(label_selector),
            _filter("instance-state-name", *_STATES),
        ]
        with _calling(f"list instances ({label_selector})"):
            return self._map_servers(list(self._instances(filters)))

    def read_server(self, server_id: str, created_at: datetime | None = None) -> CloudServer | Gone:
        """One instance by id (DescribeInstances `InstanceIds`): its record,
        mapped as a listing maps it, a terminated one listed as gone; or Gone
        when EC2 answers InvalidInstanceID.NotFound for an instance created
        over an hour ago. EC2's eventual consistency affects an id just
        created ("Eventual consistency in the Amazon EC2 API", read
        2026-11-23), so NotFound for a younger instance, or one whose
        creation is not known, is no witness: ProviderError
        (docs/architecture/fleet-state.md, "Provider mapping")."""
        instance_id = _instance_id(server_id)
        what = f"read server {server_id}"
        try:
            return self._map_servers([self._instance(instance_id)])[0]
        except ClientError as exc:
            if _code(exc) != _INSTANCE_NOT_FOUND:
                raise ProviderError(f"{what}: {exc}") from exc
            if created_at is not None and datetime.now(timezone.utc) - created_at > _NOT_FOUND_WITNESS:
                return Gone(
                    server_id, f"DescribeInstances answered {_INSTANCE_NOT_FOUND} for an instance over an hour old"
                )
            created = created_at.isoformat(timespec="seconds") if created_at is not None else "at a time not known"
            raise ProviderError(
                f"{what}: {_INSTANCE_NOT_FOUND} for an instance created {created}, which EC2's eventual consistency "
                "allows for an id under an hour old, so it is not a witness that the instance is gone"
            ) from exc
        except (BotoCoreError, ValueError) as exc:
            raise ProviderError(f"{what}: {exc}") from exc

    def create_server(self, request: ServerRequest) -> CloudServer:
        return self._create(request, market=self._market, shutdown=_SERVER_SHUTDOWN)

    def create_builder(self, request: ServerRequest) -> CloudServer:
        """The bake's builder (cassini-9rx5.39): on-demand whatever the
        pool's market, from the launch template that stops on shutdown, so
        the power-off its sealed cloud-init does leaves a stopped instance
        whose root volume snapshot_server can image. Everything else is a
        server's."""
        return self._create(request, market=_BUILDER_MARKET, shutdown=_BUILDER_SHUTDOWN)

    def _create(self, request: ServerRequest, *, market: str, shutdown: ShutdownBehaviorType) -> CloudServer:
        what = f"create server {request.name!r}"
        self._refuse_what_ec2_cannot_honor(request)
        self._refuse_a_name_already_live(request.name)
        image_id, root_device = self._image(request.image)
        vpc_id, subnets = self._default_subnets(request.locations)
        group_id = self._security_group(vpc_id)
        template_id = self._launch_template(group_id, shutdown)
        params = self._fleet_request(request, image_id, root_device, template_id, subnets, market)
        try:
            # ec2 model CreateFleet, `Type: instant - The EC2 Fleet places a
            # synchronous one-time request for your desired capacity, and
            # returns errors for any instances that could not be launched.`
            # The response's `Instances` and `Errors` are "Supported only for
            # fleets of type instant". `ClientToken` is an idempotencyToken
            # member, so botocore fills a fresh uuid4 once per call and keeps
            # it across its own retries (botocore/handlers.py
            # `generate_idempotent_uuid`): a retried request launches nothing
            # twice, and a later create is never mistaken for this one.
            response = self.ec2.create_fleet(**params)
        except ClientError as exc:
            raise ProviderError(f"{what}: {exc}") from exc
        except BotoCoreError as exc:
            raise ProviderError(f"{what}: {exc}; the server may exist, list the servers to see") from exc
        zone_of = {subnet: zone for zone, subnet in subnets}
        for launched in response.get("Instances") or ():
            for instance_id in launched.get("InstanceIds") or ():
                return CloudServer(
                    id=instance_id,
                    name=request.name,
                    server_type=str(launched.get("InstanceType", "")),
                    location=str(launched.get("AvailabilityZone") or zone_of.get(launched.get("SubnetId") or "", "")),
                    # A new instance is pending (ec2 model InstanceState); the
                    # listing gives its launch time from then on.
                    status="pending",
                    created_at=datetime.now(timezone.utc),
                    labels=dict(request.labels),
                    reported=_STATES["pending"],
                    billing_dimensions={
                        "market": market,
                        "created-at-basis": "observed-create-response",
                        "region": self.ec2.meta.region_name,
                        "root-type": "gp3",
                        "root-gb": str(self._root_volume_gb),
                        "root-iops": str(self._root_iops),
                        "root-throughput": str(self._root_throughput),
                    },
                )
        errors = response.get("Errors") or ()
        refused = [self._refusal(error, zone_of) for error in errors]
        if any(error.get("ErrorCode") in _CAPACITY_CODES for error in errors):
            raise OutOfCapacity(f"no {market} capacity for server {request.name!r}: " + "; ".join(refused))
        raise ProviderError(f"{what}: EC2 launched nothing: " + ("; ".join(refused) or "and reported no error"))

    def set_labels(self, server_id: str, labels: Mapping[str, str]) -> CloudServer:
        instance_id = _instance_id(server_id)
        reserved = sorted(k for k in labels if k in _RESERVED_TAGS or k.startswith(_AWS_TAG_PREFIX))
        if reserved:
            raise ProviderError(f"set labels on {server_id}: {reserved} are not fleet labels and are never written")
        with _calling(f"set labels on {server_id}"):
            current = _labels(_tags_of(self._instance(instance_id)))
            if labels:
                # ec2 model CreateTags: "Adds or overwrites only the specified
                # tags for the specified Amazon EC2 resource or resources."
                self.ec2.create_tags(Resources=[instance_id], Tags=_tag_list(labels))
            removed = sorted(set(current) - set(labels))
            if removed:
                # ec2 model DeleteTags.Tags: "If you omit this parameter, we
                # delete all user-defined tags for the specified resources."
                # That would take Project with them and leave the instance
                # out of the IAM policy's reach, so the call is made only
                # with keys, and only the keys being dropped.
                self.ec2.delete_tags(Resources=[instance_id], Tags=[{"Key": key} for key in removed])
            return self._map_servers([self._instance(instance_id)])[0]

    def delete_server(self, condemned: Condemned) -> Termination | None:
        # ec2 model TerminateInstances: "Terminates (deletes) the specified
        # instances. This operation is idempotent; if you terminate an
        # instance more than once, each call succeeds." Termination, not a
        # stop: a stopped instance's volume is still billed. An instance
        # without the Project tag is refused by the IAM policy
        # (ChangeOnlyFleetResources) and reported. Only what the delete gate
        # condemned is deleted (cassini-2i57.9); a plain id is a TypeError.
        server_id = condemned_id(condemned)
        instance_id = _instance_id(server_id)
        try:
            terminated = self.ec2.terminate_instances(InstanceIds=[instance_id])
        except ClientError as exc:
            if _code(exc) == _INSTANCE_NOT_FOUND:
                confirmed = self._confirm_gone(condemned, exc)
                if not condemned.builder:
                    return None
                return self._builder_termination(condemned, confirmed, None) or self._await_builder_termination(
                    condemned, None
                )
            raise ProviderError(f"delete server {server_id}: {exc}") from exc
        except BotoCoreError as exc:
            raise ProviderError(f"delete server {server_id}: {exc}") from exc

        if not condemned.builder:
            return None
        terminal_at = next(
            (
                self._termination_clock()
                for change in terminated.get("TerminatingInstances", ())
                if change.get("InstanceId") == instance_id
                and change.get("CurrentState", {}).get("Name") == "terminated"
            ),
            None,
        )
        return self._await_builder_termination(condemned, terminal_at)

    def _await_builder_termination(self, condemned: Condemned, terminal_at: datetime | None) -> Termination | None:
        # An accepted TerminateInstances normally reports shutting-down.
        # Give it a short window to report terminated, then leave pricing to
        # capture any terminal evidence it gets on a later reconciliation.
        for delay in (0.0, 1.0, 2.0, 4.0, 5.0):
            if delay:
                time.sleep(delay)
            try:
                record = self.read_server(condemned.server_id, condemned.created_at)
            except ProviderError:
                record = None
            termination = self._builder_termination(condemned, record, terminal_at)
            if termination is not None:
                return termination
        return None

    def _builder_termination(
        self, condemned: Condemned, record: CloudServer | Gone | None, terminal_at: datetime | None
    ) -> Termination | None:
        observed_at = self._termination_clock()
        if isinstance(record, Gone):
            if record.server_id != condemned.server_id:
                return None
            terminal_at = terminal_at or observed_at
        elif record is not None:
            if (record.id, record.name, record.created_at) != (
                condemned.server_id,
                condemned.name,
                condemned.created_at,
            ):
                return None
            if record.gone:
                terminal_at = terminal_at or observed_at
                dimensions = dict(record.billing_dimensions)
                raw = dimensions.pop("resource-ended-at", None)
                if raw is not None:
                    native = datetime.fromisoformat(raw)
                    before = condemned.server.billing_dimensions.get("compute-ended-at")
                    # A stop clock may survive in DescribeInstances. Treat
                    # it as a resource clock only when it follows that stop.
                    if condemned.created_at < native <= terminal_at and (
                        before is None or native > datetime.fromisoformat(before) or condemned.server.gone
                    ):
                        if condemned.server.reported is Reported.OFF:
                            dimensions.pop("compute-ended-at", None)
                            dimensions.pop("interruption-cause", None)
                        return Termination(native, "provider-termination", dimensions)
        if terminal_at is not None and terminal_at > condemned.created_at:
            return Termination(terminal_at, "observed-termination")
        return None

    def _confirm_gone(self, condemned: Condemned, not_found: ClientError) -> CloudServer | Gone:
        """Whether a terminate EC2 answered InvalidInstanceID.NotFound for
        is done: returns when it is, raises ProviderError when it is not
        (cassini-2i57.9).

        "Eventual consistency in the Amazon EC2 API" (read 2026-11-23): such
        a NotFound "does not mean that the instance is or will be
        terminated". So DescribeInstances by id decides. Listed
        `shutting-down` or `terminated`, the instance is going: done. Listed
        in any other state, it is not. NotFound again is a witness of `gone`
        only for an instance created over an hour ago, as the page bounds
        the lag on a new id (docs/architecture/fleet-state.md, "Provider
        mapping"); for a younger one it is not confirmed, and the next look
        decides. The read is read_server()'s, the look's own read by id
        (cassini-2i57.23)."""
        what = f"delete server {condemned.server_id}"
        try:
            record = self.read_server(condemned.server_id, condemned.created_at)
        except ProviderError as exc:
            raise ProviderError(f"{what}: not confirmed: the terminate answered {not_found}; then {exc}") from exc
        if isinstance(record, Gone) or record.reported in _GOING:
            return record
        raise ProviderError(
            f"{what}: the terminate answered NotFound, but DescribeInstances lists the instance {record.status}: "
            "not deleted"
        )

    def snapshot_server(self, server_id: str, description: str, labels: Mapping[str, str]) -> CloudImage:
        """An AMI of the instance, with an EBS snapshot of each of its
        volumes (cassini-9rx5.16). Needs no network path to the server.

        ec2 model CreateImage: "Creates an Amazon EBS-backed AMI from an
        Amazon EBS-backed instance that is either running or stopped."
        `NoReboot` true: "The instance is not rebooted before creating the
        image. This creates crash-consistent snapshots"; the default would
        reboot it first. The disk is taken as it is, as Hetzner's
        create_image takes it, and an unreachable guest is not restarted in
        the middle of a decision about it; the bake's builder is stopped
        already, so there is nothing to reboot. `Name` is the description
        with the moment and the instance after it (_image_name), since EC2
        refuses a name in use; a pool's image is found by its description
        (_image). `TagSpecifications`: "To tag the
        AMI, the value for ResourceType must be image ... To tag the
        snapshots ... the value for ResourceType must be snapshot." The IAM
        policy grants CreateImage on the instance only when it carries
        Project (ImageOnlyFleetInstancesAndVolumes), and on the image and
        its snapshots only when the request tags them with it
        (CreateTaggedSecurityGroupsTemplatesAndImages, TagWhileCreating).
        The answer is the image id alone (CreateImageResult.ImageId); the
        image is `pending` until its snapshots are written.
        """
        instance_id = _instance_id(server_id)
        reserved = sorted(k for k in labels if k in _RESERVED_TAGS or k.startswith(_AWS_TAG_PREFIX))
        if reserved:
            raise ProviderError(f"snapshot {server_id}: {reserved} are not fleet labels and are never written")
        tags = {**_REQUIRED_TAGS, **labels}
        name = _image_name(description, instance_id, datetime.now(timezone.utc))
        with _calling(f"snapshot server {server_id}"):
            response = self.ec2.create_image(
                InstanceId=instance_id,
                Name=name,
                Description=description,
                NoReboot=True,
                TagSpecifications=_tag_specs(tags, "image", "snapshot"),
            )
        return CloudImage(
            id=str(response["ImageId"]),
            description=description,
            # The listing gives the image's own CreationDate from then on.
            created_at=datetime.now(timezone.utc),
            labels=dict(labels),
            # Just requested: `pending`, being written.
            ready=False,
            failed=False,
            writing=True,
        )

    def list_images(self, label_selector: str) -> list[CloudImage]:
        """The account's own AMIs carrying Project and every selector label,
        ready, pending, or failed, except those already deregistered.

        ec2 model DescribeImages `Owners`: "self" is the sender's own
        account, so no public image with matching tags is listed; the
        paginator follows `NextToken` and yields each page's `Images`
        (paginators-1.json DescribeImages). Allowed by the policy's
        ReadOnly `ec2:Describe*`.
        """
        filters = [_filter("tag:Project", _REQUIRED_TAGS["Project"]), *_selector_filters(label_selector)]
        with _calling(f"list images ({label_selector})"):
            images = [
                image
                for page in self.ec2.get_paginator("describe_images").paginate(Owners=["self"], Filters=filters)
                for image in page.get("Images") or ()
                if image.get("State") != _IMAGE_DEREGISTERED
            ]
            return [_cloud_image(image) for image in images]

    def delete_image(self, image_id: str) -> None:
        """Deregister the AMI and delete its EBS snapshots with it, which
        are billed until they are deleted.

        ec2 model DeregisterImageRequest.DeleteAssociatedSnapshots:
        "Specifies whether to delete the snapshots associated with the AMI
        during deregistration", reported per snapshot in
        DeregisterImageResult.DeleteSnapshotResults. A snapshot left behind
        is no longer found through its image, so it is an error naming it.
        An image already gone is the end state the caller asked for. The
        policy grants DeregisterImage and DeleteSnapshot only on resources
        carrying Project (ChangeOnlyFleetResources).
        """
        ami = _image_id(image_id)
        try:
            response = self.ec2.deregister_image(ImageId=ami, DeleteAssociatedSnapshots=True)
        except ClientError as exc:
            if _code(exc) in _IMAGE_GONE:
                return
            raise ProviderError(f"delete image {image_id}: {exc}") from exc
        except BotoCoreError as exc:
            raise ProviderError(f"delete image {image_id}: {exc}") from exc
        left = [
            f"{r.get('SnapshotId')} ({r.get('ReturnCode')})"
            for r in response.get("DeleteSnapshotResults") or ()
            if r.get("ReturnCode") not in _SNAPSHOT_GONE
        ]
        if left:
            raise ProviderError(f"delete image {image_id}: deregistered, but its snapshots stay: {', '.join(left)}")

    # --- reads --------------------------------------------------------------

    def _instances(self, filters: Sequence[FilterTypeDef]) -> Iterator[dict[str, Any]]:
        """Every instance matching `filters`, every page. The paginator
        follows `NextToken` and yields each page's `Reservations`
        (botocore/data/ec2/2016-11-15/paginators-1.json DescribeInstances)."""
        for page in self.ec2.get_paginator("describe_instances").paginate(Filters=filters):
            for reservation in page.get("Reservations") or ():
                yield from reservation.get("Instances") or ()

    def _instance(self, instance_id: str) -> dict[str, Any]:
        """The one instance `instance_id` names, as DescribeInstances
        answered it. An answer that holds no single instance -- none, or
        several -- is a ProviderError naming the read (cassini-2i57.16, the
        review's PP-06: it was a bare ValueError), so no caller of the port
        meets an exception the contract does not name."""
        reservations = self.ec2.describe_instances(InstanceIds=[instance_id]).get("Reservations") or ()
        instances = [instance for reservation in reservations for instance in reservation.get("Instances") or ()]
        if len(instances) != 1:
            raise ProviderError(
                f"read instance {instance_id}: DescribeInstances answered {len(instances)} instances, not one"
            )
        return dict(instances[0])

    def _refuse_what_ec2_cannot_honor(self, request: ServerRequest) -> None:
        what = f"create server {request.name!r}"
        if not (request.server_types and request.locations):
            # OutOfCapacity claims every pair was refused; with no pair to
            # try, nothing was.
            raise ProviderError(f"{what}: the request names no instance type or no availability zone")
        if request.ssh_keys:
            # A key pair is its own resource in a launch, and the IAM policy
            # grants CreateFleet none; the shipped cloud-init authorizes the
            # fleet's key itself.
            raise ProviderError(f"{what}: EC2 servers take no key pair; the cloud-init authorizes the ssh key")
        if request.firewalls:
            raise ProviderError(
                f"{what}: EC2 servers use the adapter's own {_SECURITY_GROUP!r} security group, not {request.firewalls}"
            )
        if request.ipv6:
            raise ProviderError(f"{what}: the default VPC's subnets have no IPv6")
        if request.user_data is not None:
            size = len(_compressed(request.user_data))
            if size > _USER_DATA_LIMIT:
                raise ProviderError(
                    f"{what}: the cloud-init is {size} bytes gzip-compressed, over EC2's {_USER_DATA_LIMIT} byte limit"
                )

    def _refuse_a_name_already_live(self, name: str) -> None:
        """EC2 lets instances share a Name tag; the fleet cannot, because the
        name is the server's tailnet hostname and its ssh alias. The same
        refusal Hetzner makes server-side (`uniqueness_error`)."""
        filters = [
            _filter("tag:Project", _REQUIRED_TAGS["Project"]),
            _filter(f"tag:{_NAME_TAG}", name),
            _filter("instance-state-name", *_LIVE_STATES),
        ]
        with _calling(f"look for a server named {name!r}"):
            existing = [i["InstanceId"] for i in self._instances(filters)]
        if existing:
            raise ProviderError(
                f"create server {name!r}: {existing} already carry the name, possibly this server from a "
                "retried request, so list the servers before trying again"
            )

    def _image(self, image: str) -> tuple[str, str]:
        """The pool's `image` as (AMI id, root device name).

        An AMI id as is; an SSM parameter path (`/aws/service/canonical/...`)
        through SSM GetParameter (ssm model `GetParameterResult.Parameter
        .Value`); anything else as the description of one of the account's
        own available images carrying the Project tag, the newest winning,
        as the Hetzner adapter finds a snapshot. A description, not a name:
        each bake names its image anew, since EC2 refuses a name in use, and
        describes it as the pool's `image` (cassini-9rx5.39). The root
        device comes from the image itself
        (ec2 model `Image.RootDeviceName`): the gp3 mapping must name it, or
        EC2 adds a second volume instead of sizing the root.
        """
        with _calling(f"resolve image {image!r}"):
            if image.startswith("/"):
                image = self.ssm.get_parameter(Name=image)["Parameter"]["Value"]
            if image.startswith("ami-"):
                images = self.ec2.describe_images(ImageIds=[image])["Images"]
            else:
                # ec2 model DescribeImages `Owners`: "self" is the sender's
                # own account; `description - The description of the image
                # (provided during image creation)`.
                images = self.ec2.describe_images(
                    Owners=["self"],
                    Filters=[
                        _filter("description", image),
                        _filter("tag:Project", _REQUIRED_TAGS["Project"]),
                        _filter("state", "available"),
                    ],
                )["Images"]
        if not images:
            raise ProviderError(
                f"resolve image {image!r}: no available image described so and tagged Project=cassini-fleet"
            )
        # The one ordering rule every adapter applies to a provider's
        # images (ports.newest, over policy.newest_key, cassini-2i57.16),
        # on the candidates as EC2 listed them; the winner's root device is
        # read from EC2's own record of it, the one thing a CloudImage does
        # not carry.
        picked = newest([_cloud_image(i) for i in images])
        if picked is None:
            raise ProviderError(
                f"resolve image {image!r}: no available image described so and tagged Project=cassini-fleet"
            )
        root_device = next((i.get("RootDeviceName") for i in images if i["ImageId"] == picked.id), None)
        if not root_device:
            raise ProviderError(f"resolve image {image!r}: image {picked.id} names no root device")
        return picked.id, str(root_device)

    def _default_subnets(self, zones: tuple[str, ...]) -> tuple[str, list[tuple[str, str]]]:
        """The default VPC's id, and (zone, subnet id) for each requested
        zone from its default subnets (ec2 model DescribeVpcs `is-default`,
        DescribeSubnets `vpc-id` and `default-for-az`). Their instances get a
        public IPv4, which Tailscale and the build's pulls go out through."""
        with _calling("find the default VPC"):
            vpcs = self.ec2.describe_vpcs(Filters=[_filter("is-default", "true")])["Vpcs"]
        if len(vpcs) != 1:
            raise ProviderError(f"this region has {len(vpcs)} default VPCs; the fleet launches into exactly one")
        vpc_id = vpcs[0]["VpcId"]
        with _calling(f"list the default subnets of {vpc_id}"):
            found = self.ec2.describe_subnets(Filters=[_filter("vpc-id", vpc_id), _filter("default-for-az", "true")])[
                "Subnets"
            ]
        by_zone = {s["AvailabilityZone"]: s["SubnetId"] for s in found}
        missing = [zone for zone in zones if zone not in by_zone]
        if missing:
            raise ProviderError(f"no default subnet in {missing} in {vpc_id}; the pool's locations are zones")
        return str(vpc_id), [(zone, by_zone[zone]) for zone in zones]

    # --- the shared network pieces -------------------------------------------

    def _security_group(self, vpc_id: str) -> str:
        """The fleet's security group in `vpc_id`, made on first use, with
        its one rule put back if it is missing. A new group already allows
        all egress (ec2 model CreateSecurityGroup)."""
        filters = [
            _filter("group-name", _SECURITY_GROUP),
            _filter("vpc-id", vpc_id),
            _filter("tag:Project", _REQUIRED_TAGS["Project"]),
        ]
        with _calling(f"find security group {_SECURITY_GROUP!r}"):
            groups = self.ec2.describe_security_groups(Filters=filters)["SecurityGroups"]
            if not groups:
                try:
                    self.ec2.create_security_group(
                        GroupName=_SECURITY_GROUP,
                        Description="cassini fleet servers: Tailscale direct connections only",
                        VpcId=vpc_id,
                        TagSpecifications=_tag_specs(_REQUIRED_TAGS, "security-group"),
                    )
                except ClientError as exc:
                    # Another create made it first.
                    if _code(exc) != _GROUP_TAKEN:
                        raise
                groups = self.ec2.describe_security_groups(Filters=filters)["SecurityGroups"]
        if not groups:
            raise ProviderError(
                f"a security group named {_SECURITY_GROUP!r} exists in {vpc_id} without the Project tag; "
                "the fleet cannot change it"
            )
        group = groups[0]
        rule: IpPermissionTypeDef = {
            "IpProtocol": "udp",
            "FromPort": _TAILSCALE_UDP_PORT,
            "ToPort": _TAILSCALE_UDP_PORT,
            "IpRanges": [{"CidrIp": _ANYWHERE}],
        }
        has_rule = any(
            p.get("IpProtocol") == "udp"
            and p.get("FromPort") == _TAILSCALE_UDP_PORT
            and p.get("ToPort") == _TAILSCALE_UDP_PORT
            and any(r.get("CidrIp") == _ANYWHERE for r in p.get("IpRanges") or ())
            for p in group.get("IpPermissions") or ()
        )
        if not has_rule:
            # No TagSpecifications: tagging the rule would be a CreateTags
            # whose create action the IAM policy does not list.
            with _calling(f"allow UDP {_TAILSCALE_UDP_PORT} into {group['GroupId']}"):
                self.ec2.authorize_security_group_ingress(GroupId=group["GroupId"], IpPermissions=[rule])
        return str(group["GroupId"])

    def _launch_template(self, group_id: str, shutdown: ShutdownBehaviorType) -> str:
        """The launch template CreateFleet needs (ec2 model CreateFleet:
        `LaunchTemplateConfigs` is required). It carries what an override
        cannot (FleetLaunchTemplateOverridesRequest has no member for any
        of them); everything per server goes in the overrides and the
        request. The ec2 model's RequestLaunchTemplateData members:

        - `SecurityGroupIds`, "The IDs of the security groups."
        - `IamInstanceProfile`, "The name or Amazon Resource Name (ARN) of
          an IAM instance profile" (LaunchTemplateIamInstanceProfile
          SpecificationRequest `Name`). The one role the user may pass
          (PassOnlyTheServerRoleToEc2), for the servers' ECR pulls.
        - `InstanceInitiatedShutdownBehavior`, "Indicates whether an
          instance stops or terminates when you initiate shutdown from the
          instance ... Default: stop" (ShutdownBehavior `stop | terminate`).
          `terminate` for a server: the idle guard's power-off ends the
          instance and its root volume, which a stopped instance would go on
          paying for. `stop` for the bake's builder (cassini-9rx5.39): its
          power-off is the end of its bake, and its stopped disk is imaged.
        - `MetadataOptions` (LaunchTemplateInstanceMetadataOptionsRequest):
          `HttpTokens` `required`, "IMDSv2 is required"; `HttpEndpoint`
          `enabled`; `HttpPutResponseHopLimit` 1, "The larger the number, the
          further instance metadata requests can travel", set rather than left
          to a default an image or the account may raise, so a container on
          the rootful bridge, one hop past the host, gets no token
          (cassini-9rx5.42 review); and `InstanceMetadataTags` `enabled`, "to allow access
          to instance tags from the instance metadata. ... Default:
          disabled", which is how the guard reads the controller's stamps
          without a credential. An override's metadata options
          (FleetInstanceMetadataOptionsRequest) have no InstanceMetadataTags
          member, so the overrides set none and these apply.

        A template's data is fixed once made, so the name carries a hash of
        it, the group included: changed data gets a new template, and an
        older one is never found again. The builder's and the servers'
        templates differ only in the shutdown behavior, so each has its own
        name. The template is tagged Project at the create, as
        CreateTaggedSecurityGroupsTemplatesAndImages requires.
        """
        data: RequestLaunchTemplateDataTypeDef = {
            "SecurityGroupIds": [group_id],
            "IamInstanceProfile": {"Name": _INSTANCE_PROFILE},
            "InstanceInitiatedShutdownBehavior": shutdown,
            "MetadataOptions": {
                "HttpTokens": "required",
                "HttpEndpoint": "enabled",
                "HttpPutResponseHopLimit": 1,
                "InstanceMetadataTags": "enabled",
            },
        }
        digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:12]
        name = f"{_SECURITY_GROUP}-{digest}"
        filters = [_filter("launch-template-name", name)]
        with _calling(f"find launch template {name!r}"):
            found = self.ec2.describe_launch_templates(Filters=filters)["LaunchTemplates"]
            if found:
                return str(found[0]["LaunchTemplateId"])
            try:
                created = self.ec2.create_launch_template(
                    LaunchTemplateName=name,
                    LaunchTemplateData=data,
                    TagSpecifications=_tag_specs(_REQUIRED_TAGS, "launch-template"),
                )
                return str(created["LaunchTemplate"]["LaunchTemplateId"])
            except ClientError as exc:
                if _code(exc) != _TEMPLATE_TAKEN:
                    raise
            found = self.ec2.describe_launch_templates(Filters=filters)["LaunchTemplates"]
        if not found:
            raise ProviderError(f"launch template {name!r} was reported taken and then not found")
        return str(found[0]["LaunchTemplateId"])

    # --- the create itself ------------------------------------------------------

    def _fleet_request(
        self,
        request: ServerRequest,
        image_id: str,
        root_device: str,
        template_id: str,
        subnets: list[tuple[str, str]],
        market: str,
    ) -> dict[str, Any]:
        """CreateFleet's parameters for one server, in `market`.

        One override per (instance type, zone), each with "only one subnet
        ID" as an instant fleet requires (FleetLaunchTemplateOverridesRequest
        .SubnetId). `Priority` follows the pool's type order ("The lower the
        number, the higher the priority"), every zone of a type alike, so
        EC2 picks the zone. Spot uses capacity-optimized-prioritized: "EC2
        implements the priorities on a best-effort basis, but optimizes for
        capacity first" (SpotAllocationStrategy), the least chance of an
        interruption with the first type preferred. On-demand uses
        `prioritized`: "launching the highest priority first"
        (FleetOnDemandAllocationStrategy).

        `ImageId` and `BlockDeviceMappings` in an override and
        `LaunchTemplateSpecificationUserData` are each "Supported only for
        fleets of type instant", as is tagging the instance and volume
        from the request: "If the fleet type is instant, specify a resource
        type of fleet to tag the fleet, instance to tag the instances at
        launch, volume to tag the volumes at launch" (CreateFleet
        .TagSpecifications). Those are the tags the IAM policy's
        `aws:RequestTag/Project` condition reads.
        """
        name_tag = {**_REQUIRED_TAGS, _NAME_TAG: request.name}
        root = {
            "DeviceName": root_device,
            "Ebs": {
                "VolumeType": "gp3",
                "VolumeSize": self._root_volume_gb,
                "Throughput": self._root_throughput,
                "Iops": self._root_iops,
                "DeleteOnTermination": True,
            },
        }
        overrides = [
            {
                "InstanceType": instance_type,
                "SubnetId": subnet_id,
                "Priority": float(rank),
                "ImageId": image_id,
                "BlockDeviceMappings": [root],
            }
            for rank, instance_type in enumerate(request.server_types)
            for _zone, subnet_id in subnets
        ]
        spec: dict[str, Any] = {"LaunchTemplateId": template_id, "Version": "$Latest"}
        if request.user_data is not None:
            # The member is "base64-encoded user data", and botocore encodes
            # `UserData` only for RunInstances and CreateLaunchConfiguration
            # (botocore/handlers.py `base64_encode_user_data`), so it is
            # encoded here, after gzip (module docstring).
            spec["LaunchTemplateSpecificationUserData"] = base64.b64encode(_compressed(request.user_data)).decode()
        params: dict[str, Any] = {
            "Type": "instant",
            "TargetCapacitySpecification": {"TotalTargetCapacity": 1, "DefaultTargetCapacityType": market},
            "LaunchTemplateConfigs": [{"LaunchTemplateSpecification": spec, "Overrides": overrides}],
            "TagSpecifications": [
                *_tag_specs(name_tag, "fleet", "volume"),
                *_tag_specs({**name_tag, **request.labels}, "instance"),
            ],
        }
        if market == "spot":
            params["SpotOptions"] = {
                "AllocationStrategy": "capacity-optimized-prioritized",
                # The default, said out loud: a reclaimed server is deleted,
                # never stopped and billed for its volume.
                "InstanceInterruptionBehavior": "terminate",
            }
        else:
            params["OnDemandOptions"] = {"AllocationStrategy": "prioritized"}
        return params

    @staticmethod
    def _refusal(error: Mapping[str, Any], zone_of: Mapping[str, str]) -> str:
        """One CreateFleetError (ErrorCode, ErrorMessage, and the override it
        was for) as `type/zone: code: message`."""
        override = (error.get("LaunchTemplateAndOverrides") or {}).get("Overrides") or {}
        subnet = override.get("SubnetId", "")
        where = f"{override.get('InstanceType', '?')}/{zone_of.get(subnet, subnet or '?')}"
        return f"{where}: {error.get('ErrorCode', '?')}: {error.get('ErrorMessage', '')}"


def connect(
    profile: str,
    *,
    market: str,
    region: str = "eu-central-1",
    root_volume_gb: int = 600,
    root_throughput_mibps: int = 500,
    root_iops: int = 6000,
) -> AwsProvider:
    """An adapter whose credentials come from the AWS profile `profile`
    (cassini-fleet) in `region`, the one region the IAM policy allows.

    `boto3.Session(..., region_name=None, botocore_session=None,
    profile_name=None, ...)` sets the session's `profile` config variable
    (boto3/session.py); a profile in neither the config nor the credentials
    file is `ProfileNotFound` (botocore/session.py `get_scoped_config`), a
    BotoCoreError. The explicit region wins over the profile's own.
    """
    try:
        session = boto3.Session(profile_name=profile, region_name=region)
        ec2 = session.client("ec2", config=_CLIENT_CONFIG)
        ssm = session.client("ssm", config=_CLIENT_CONFIG)
    except BotoCoreError as exc:
        raise ProviderError(f"AWS profile {profile!r}: {exc}") from exc
    return AwsProvider(
        ec2,
        ssm,
        market=market,
        root_volume_gb=root_volume_gb,
        root_throughput_mibps=root_throughput_mibps,
        root_iops=root_iops,
        pricing_factory=lambda: session.client("pricing", region_name="us-east-1", config=_CLIENT_CONFIG),
        root_reader_factory=lambda: session.client("ec2", region_name=ec2.meta.region_name, config=_ROOT_VOLUME_CONFIG),
    )


class ParameterStore:
    """The fleet's secrets in AWS SSM Parameter Store (cassini-2i57.5): a
    credential setting `ssm:<name>` reads parameter `<name>` here.

    One GetParameter per parameter, with `WithDecryption` so a SecureString
    comes back as its plain value (ssm model `GetParameterRequest.Name`,
    `.WithDecryption`; `GetParameterResult.Parameter.Value`). An error names
    the parameter and what AWS said (a ClientError carries the code and
    AWS's message, never a value) and is a ProviderError, like every call
    this module makes.
    """

    def __init__(self, client: Any) -> None:
        self.client = client

    def read(self, name: str) -> str:
        """The parameter's value. Raises ParameterAbsent when SSM answers
        ParameterNotFound (ssm model `GetParameter` errors), a ProviderError
        for every other failure."""
        what = f"read the SSM parameter {name}"
        with _calling(what):
            try:
                value = self.client.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
            except ClientError as exc:
                if _code(exc) == "ParameterNotFound":
                    raise ParameterAbsent(f"{what}: {exc}") from exc
                raise
        return str(value)


def parameter_store(profile: str | None, region: str) -> ParameterStore:
    """The SSM client the fleet's secrets are read with: the AWS profile
    `profile` (configuration `secrets_profile`; None is boto3's default
    credential chain) in `region` (`secrets_region`). Unrelated to a pool's
    own profile, which is the EC2 adapter's (connect())."""
    try:
        session = boto3.Session(profile_name=profile, region_name=region)
        client = session.client("ssm", config=_CLIENT_CONFIG)
    except BotoCoreError as exc:
        raise ProviderError(f"AWS profile {profile or 'default'!r} for the fleet's secrets: {exc}") from exc
    return ParameterStore(client)
