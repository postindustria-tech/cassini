"""The AWS EC2 adapter, driven through real botocore clients (cassini-9rx5.15).

Every test except the live one builds real `ec2` and `ssm` clients and hands
them to the adapter the way `aws.connect()` does. `FakeAWS` answers each call
at botocore's own `before-call` hook, the one `botocore.stub.Stubber` uses,
so botocore still validates every request against the EC2 and SSM service
models, and `FakeAWS` validates every answer against the same models. Unlike
the Stubber it keeps state: an instance it launched is there to list, tag,
and terminate, so a test asserts what the account holds, not the order of
calls. No request is signed or sent: an answer at `before-call` ends the call
(botocore client.py, `_make_api_call`), and a call `FakeAWS` does not model
fails the test instead of reaching AWS.

`FakeAWS` also enforces the parts of the IAM policy the adapter must satisfy
(pi-terraform `cassini_fleet_ec2.json`): a create without
`Project=cassini-fleet` on each resource it makes is refused, and so is any
tag change that names `Project` outside a create (`KeepTheProjectTag`),
an image of an instance without it, and a deregistration of an image
without it (cassini-9rx5.16). A launch whose template names an instance
profile other than cassini-fleet-server is refused, as the user's one
iam:PassRole grant (`PassOnlyTheServerRoleToEc2`) refuses it.

The questions the fleet asks of the adapter, and the tests that answer them:

    which temporary servers exist?          listing filters by the fleet tag, reads every page
    is every resource ours, and tagged?     every create carries Project and Owner
    how is a server asked for?              one instant fleet: every type in every zone, spot first-choice by type
    no spot capacity?                       OutOfCapacity, and the on-demand pool takes the same request
    a refusal that is not about capacity?   ProviderError, never OutOfCapacity
    reachable how?                          one security group, inbound UDP 41641 only
    what does the launch template hold?     terminate on shutdown, IMDSv2 with tags, the server role
    a template made with older data?        never launched from: a new name, a new template
    a spot instance taken back by AWS?      listed as reclaimed
    delete a server that is already gone?   success
    a server that cannot be reached?        an image of its disk, Project-tagged, no reboot
    which snapshots are the fleet's?        the account's own images with the labels asked for
    delete a snapshot?                      deregistered with its EBS snapshots, twice is fine
    a powered-off instance?                 off only when its own OS stopped it; else stopped
    the bake's builder?                     on-demand, from a template that stops on shutdown
    two images of one pool?                 names that do not clash; found by description
    the cloud-init?                         gzip-compressed, the 16 KB limit counted compressed
"""

from __future__ import annotations

import base64
import copy
import gzip
import itertools
import os
import random
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import botocore.session
import pytest
from botocore.awsrequest import AWSResponse
from botocore.exceptions import EndpointConnectionError
from botocore.validate import validate_parameters

from cassini.fleet.domain import EPHEMERAL_SELECTOR, FLEET_LABEL, POOL_LABEL, ServerRequest
from cassini.fleet.phases import Reported
from cassini.fleet.ports import Gone, OutOfCapacity, ProviderError
from tests.fleet_world import condemned

REGION = "eu-central-1"
ZONES = ("eu-central-1a", "eu-central-1b", "eu-central-1c")
TYPES = ("m7a.12xlarge", "c7a.24xlarge", "m7a.16xlarge")
# The parameter the ticket names for Ubuntu 24.04.
UBUNTU_SSM = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
UBUNTU_AMI = "ami-0ubuntu2404000001"
CANONICAL = "099720109477"
ACCOUNT = "123456789012"
REQUIRED_TAGS = {"Project": "cassini-fleet", "Owner": "maintainer.mirin"}
FLEET_LABELS = {FLEET_LABEL: "ephemeral", POOL_LABEL: "burst"}
# The instance profile pi-terraform makes (aws-cassini-fleet/server-role.tf),
# the one role the cassini-fleet user may pass to EC2.
SERVER_PROFILE = "cassini-fleet-server"


# 24 KiB of base64 from a seeded generator: printable, one line, and
# gzip cannot shrink it below 16 KiB.
_INCOMPRESSIBLE = base64.b64encode(random.Random(39).randbytes(24 * 1024)).decode()


def _tags(tags: dict[str, str]) -> list[dict[str, str]]:
    return [{"Key": k, "Value": v} for k, v in tags.items()]


def _tag_map(tags: list[dict[str, str]] | None) -> dict[str, str]:
    return {t["Key"]: t.get("Value", "") for t in tags or ()}


class AWSError(Exception):
    """Raised inside a FakeAWS handler: answered as an AWS error response."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.message = message or code


class FakeAWS:
    """The slice of EC2 and SSM the adapter uses, in memory."""

    def __init__(self) -> None:
        self.vpcs = [{"VpcId": "vpc-a4a759cd", "IsDefault": True}, {"VpcId": "vpc-other", "IsDefault": False}]
        self.subnets = [
            {"SubnetId": f"subnet-{zone[-1]}", "VpcId": "vpc-a4a759cd", "AvailabilityZone": zone, "DefaultForAz": True}
            for zone in ZONES
        ] + [{"SubnetId": "subnet-x", "VpcId": "vpc-other", "AvailabilityZone": ZONES[0], "DefaultForAz": False}]
        self.parameters = {UBUNTU_SSM: UBUNTU_AMI}
        self.images: list[dict[str, Any]] = [
            {
                "ImageId": UBUNTU_AMI,
                "Name": "ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-20261120",
                "OwnerId": CANONICAL,
                "RootDeviceName": "/dev/sda1",
                "CreationDate": "2026-11-20T00:00:00.000Z",
                "State": "available",
                "Tags": [],
            }
        ]
        self.security_groups: list[dict[str, Any]] = []
        self.launch_templates: list[dict[str, Any]] = []
        self.instances: dict[str, dict[str, Any]] = {}
        # The EBS snapshots CreateImage made, by id, and the ReturnCode a
        # DeregisterImage with DeleteAssociatedSnapshots reports for one
        # (success unless a test says otherwise).
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.snapshot_delete_codes: dict[str, str] = {}
        # (lifecycle, instance type, zone) -> CreateFleet error code
        self.refuse: dict[tuple[str, str, str], str] = {}
        # An error every CreateFleet answers with, raised as a ClientError.
        self.fleet_call_error: str | None = None
        # Raised as a transport failure on every call.
        self.unreachable = False
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._ids = itertools.count(1)
        # The guest model (cassini-9rx5.39). What every instance launched
        # from then on does, one step per DescribeInstances that lists it,
        # the last step sticking: a state name it moves to, `poweroff` (its
        # own operating system shuts it down, so it stops or terminates by
        # its launch template's InstanceInitiatedShutdownBehavior), or
        # `api-stop:<reason>` (it stops for that StateReason code, or for
        # none when the reason is empty). None: it stays pending, as before.
        self.guest: list[str] | None = None
        # The cloud-init each launched instance received, gunzipped, by id.
        self.user_data: dict[str, str] = {}
        # Whether a pending image is written by the next DescribeImages that
        # lists it, as EC2 finishes one; off, an image stays pending.
        self.images_get_written = False
        # The state a pending image moves to on that listing: `available`,
        # or one EC2 gives up in, such as `failed` (cassini-9rx5.41).
        self.images_end_as = "available"
        self._image_minutes = itertools.count(0)
        self._guests: dict[str, list[str]] = {}
        # Each launched instance's InstanceInitiatedShutdownBehavior, from
        # its launch template ("stop" when the template sets none, EC2's
        # default), and the market it was launched in.
        self.shutdown_behavior: dict[str, str] = {}
        self.lifecycle: dict[str, str] = {}
        self.imaged_in_state: dict[str, tuple[str, str | None]] = {}
        self.images_at_terminate: dict[str, list[str]] = {}
        # Instances a TerminateInstances answers InvalidInstanceID.NotFound
        # for though they exist: EC2 eventual consistency (cassini-2i57.9).
        self.terminate_not_found: set[str] = set()

    # --- wiring -------------------------------------------------------------

    def attach(self, client: Any) -> Any:
        service = client.meta.service_model.service_id.hyphenize()
        client.meta.events.register_last(f"before-parameter-build.{service}", self._capture)
        client.meta.events.register(f"before-call.{service}", self._answer)
        return client

    def _capture(self, params: dict[str, Any], context: dict[str, Any], **_: Any) -> None:
        # The same `context` dict reaches before-call (client.py
        # `_make_api_call`), so the structured parameters travel with it.
        context["fake_aws_params"] = copy.deepcopy(params)

    def _answer(self, model: Any, context: dict[str, Any], **_: Any) -> tuple[AWSResponse, dict[str, Any]]:
        params = context.pop("fake_aws_params")
        self.calls.append((model.name, params))
        if self.unreachable:
            raise EndpointConnectionError(endpoint_url=f"https://ec2.{REGION}.amazonaws.com/")
        handler = getattr(self, f"_{model.name}", None)
        assert handler is not None, f"FakeAWS does not model {model.name}; the adapter would reach AWS"
        try:
            result = handler(params)
        except AWSError as exc:
            return AWSResponse(None, 400, {}, None), {
                "Error": {"Code": exc.code, "Message": exc.message},
                "ResponseMetadata": {"HTTPStatusCode": 400},
            }
        if model.output_shape is not None:
            validate_parameters(result, model.output_shape)
        return AWSResponse(None, 200, {}, None), {**result, "ResponseMetadata": {"HTTPStatusCode": 200}}

    def made(self, operation: str) -> list[dict[str, Any]]:
        return [params for name, params in self.calls if name == operation]

    def _id(self, prefix: str) -> str:
        return f"{prefix}-{next(self._ids):017x}"

    # --- helpers for tests ----------------------------------------------------

    def add_instance(
        self,
        name: str,
        tags: dict[str, str],
        state: str = "running",
        reason: str | None = None,
        lifecycle: str | None = None,
    ) -> str:
        instance_id = self._id("i")
        instance: dict[str, Any] = {
            "InstanceId": instance_id,
            "InstanceType": TYPES[0],
            "LaunchTime": datetime(2026, 11, 22, 9, 0, tzinfo=timezone.utc),
            "Placement": {"AvailabilityZone": ZONES[1]},
            "State": {"Code": 16, "Name": state},
            "PublicIpAddress": "3.120.0.10",
            "Tags": _tags({"Name": name, **tags}),
        }
        if reason is not None:
            instance["StateReason"] = {"Code": reason, "Message": reason}
        if lifecycle is not None:
            instance["InstanceLifecycle"] = lifecycle
        self.instances[instance_id] = instance
        return instance_id

    def instance_tags(self, instance_id: str) -> dict[str, str]:
        return _tag_map(self.instances[instance_id]["Tags"])

    # --- filters --------------------------------------------------------------

    @staticmethod
    def _passes(filters: list[dict[str, Any]] | None, tags: list[dict[str, str]] | None = None, **fields: Any) -> bool:
        """Whether an item passes every filter: `tag:<key>` against its tags,
        any other name against `fields`, keyed as EC2 spells the filter."""
        tag_map = _tag_map(tags)
        for f in filters or ():
            name, wanted = f["Name"], set(f["Values"])
            if name.startswith("tag:"):
                key = name.removeprefix("tag:")
                have = {tag_map[key]} if key in tag_map else set()
            elif name in fields:
                have = {fields[name]}
            else:
                raise AWSError("InvalidParameterValue", f"FakeAWS does not model the filter {name}")
            if not have & wanted:
                return False
        return True

    # --- SSM ------------------------------------------------------------------

    def _GetParameter(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params["Name"]
        if name not in self.parameters:
            raise AWSError("ParameterNotFound", f"parameter {name} not found")
        return {"Parameter": {"Name": name, "Type": "String", "Value": self.parameters[name], "Version": 1}}

    # --- EC2: reads ---------------------------------------------------------

    def _DescribeVpcs(self, params: dict[str, Any]) -> dict[str, Any]:
        filters = params.get("Filters")
        vpcs = [v for v in self.vpcs if self._passes(filters, **{"is-default": str(v["IsDefault"]).lower()})]
        return {"Vpcs": copy.deepcopy(vpcs)}

    def _DescribeSubnets(self, params: dict[str, Any]) -> dict[str, Any]:
        subnets = [
            s
            for s in self.subnets
            if self._passes(
                params.get("Filters"),
                **{
                    "vpc-id": s["VpcId"],
                    "default-for-az": str(s["DefaultForAz"]).lower(),
                    "availability-zone": s["AvailabilityZone"],
                },
            )
        ]
        return {"Subnets": copy.deepcopy(subnets)}

    def _DescribeImages(self, params: dict[str, Any]) -> dict[str, Any]:
        images = self.images
        if params.get("ImageIds"):
            images = [i for i in images if i["ImageId"] in params["ImageIds"]]
            if not images:
                raise AWSError("InvalidAMIID.NotFound", f"the image ids {params['ImageIds']} do not exist")
        if params.get("Owners"):
            owners = {ACCOUNT if o == "self" else o for o in params["Owners"]}
            images = [i for i in images if i["OwnerId"] in owners]
        images = [
            i
            for i in images
            if self._passes(
                params.get("Filters"), i["Tags"], name=i["Name"], state=i["State"], description=i.get("Description")
            )
        ]
        answer = copy.deepcopy(images)
        if self.images_get_written:
            for image in images:
                if image["State"] == "pending":
                    image["State"] = self.images_end_as
        return {"Images": answer}

    def _DescribeSecurityGroups(self, params: dict[str, Any]) -> dict[str, Any]:
        filters = params.get("Filters")
        groups = [
            g
            for g in self.security_groups
            if self._passes(filters, g["Tags"], **{"group-name": g["GroupName"], "vpc-id": g["VpcId"]})
        ]
        return {"SecurityGroups": copy.deepcopy(groups)}

    def _DescribeLaunchTemplates(self, params: dict[str, Any]) -> dict[str, Any]:
        filters = params.get("Filters")
        templates = [
            {k: v for k, v in t.items() if k != "Data"}
            for t in self.launch_templates
            if self._passes(filters, t["Tags"], **{"launch-template-name": t["LaunchTemplateName"]})
        ]
        return {"LaunchTemplates": copy.deepcopy(templates)}

    def _DescribeInstances(self, params: dict[str, Any]) -> dict[str, Any]:
        instances = list(self.instances.values())
        if params.get("InstanceIds"):
            missing = [i for i in params["InstanceIds"] if i not in self.instances]
            if missing:
                raise AWSError("InvalidInstanceID.NotFound", f"The instance IDs '{', '.join(missing)}' do not exist")
            instances = [self.instances[i] for i in params["InstanceIds"]]
        filters = params.get("Filters")
        instances = [
            i for i in instances if self._passes(filters, i["Tags"], **{"instance-state-name": i["State"]["Name"]})
        ]
        # Two instances to a page, so a listing of three needs the paginator.
        start = int(params.get("NextToken") or 0)
        page = instances[start : start + 2]
        result: dict[str, Any] = {
            "Reservations": [{"ReservationId": f"r-{i['InstanceId']}", "Instances": [copy.deepcopy(i)]} for i in page]
        }
        if start + 2 < len(instances):
            result["NextToken"] = str(start + 2)
        for instance in page:
            self._step(instance)
        return result

    def _step(self, instance: dict[str, Any]) -> None:
        """The instance's next guest step, after a listing showed it."""
        steps = self._guests.get(instance["InstanceId"])
        if not steps:
            return
        step = steps.pop(0) if len(steps) > 1 else steps[0]
        if step == "poweroff":
            # ec2 model RequestLaunchTemplateData.InstanceInitiatedShutdownBehavior:
            # "Indicates whether an instance stops or terminates when you
            # initiate shutdown from the instance".
            behavior = self.shutdown_behavior[instance["InstanceId"]]
            state = {"Code": 80, "Name": "stopped"} if behavior == "stop" else {"Code": 48, "Name": "terminated"}
            reason = "Client.InstanceInitiatedShutdown"
            instance["State"] = state
            instance["StateReason"] = {
                "Code": reason,
                "Message": f"{reason}: The instance was shut down from the operating system of the instance",
            }
        elif step.startswith("api-stop:"):
            instance["State"] = {"Code": 80, "Name": "stopped"}
            reason = step.removeprefix("api-stop:")
            if reason:
                instance["StateReason"] = {"Code": reason, "Message": reason}
            else:
                instance.pop("StateReason", None)
        else:
            instance["State"] = {"Code": 16 if step == "running" else 0, "Name": step}
        if instance["State"]["Name"] in ("stopped", "terminated"):
            self._guests[instance["InstanceId"]] = []

    # --- EC2: writes ----------------------------------------------------------

    @staticmethod
    def _create_tags(params: dict[str, Any], resource_type: str) -> dict[str, str]:
        """The tags a create puts on `resource_type`, refused without
        Project=cassini-fleet, as `aws:RequestTag/Project` refuses it."""
        tags: dict[str, str] = {}
        for spec in params.get("TagSpecifications") or ():
            if spec["ResourceType"] == resource_type:
                tags.update(_tag_map(spec["Tags"]))
        if tags.get("Project") != "cassini-fleet":
            raise AWSError("UnauthorizedOperation", f"{resource_type} created without the Project tag")
        return tags

    def _CreateSecurityGroup(self, params: dict[str, Any]) -> dict[str, Any]:
        tags = self._create_tags(params, "security-group")
        vpc = params.get("VpcId")
        if any(g["GroupName"] == params["GroupName"] and g["VpcId"] == vpc for g in self.security_groups):
            raise AWSError("InvalidGroup.Duplicate", f"The security group '{params['GroupName']}' already exists")
        group_id = self._id("sg")
        self.security_groups.append(
            {
                "GroupId": group_id,
                "GroupName": params["GroupName"],
                "Description": params["Description"],
                "VpcId": vpc,
                "OwnerId": ACCOUNT,
                "IpPermissions": [],
                "IpPermissionsEgress": [{"IpProtocol": "-1", "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}],
                "Tags": _tags(tags),
            }
        )
        return {"GroupId": group_id, "Tags": _tags(tags)}

    def _AuthorizeSecurityGroupIngress(self, params: dict[str, Any]) -> dict[str, Any]:
        [group] = [g for g in self.security_groups if g["GroupId"] == params["GroupId"]]
        if _tag_map(group["Tags"]).get("Project") != "cassini-fleet":
            raise AWSError("UnauthorizedOperation", "not a fleet security group")
        group["IpPermissions"].extend(copy.deepcopy(params["IpPermissions"]))
        return {"Return": True}

    def _CreateLaunchTemplate(self, params: dict[str, Any]) -> dict[str, Any]:
        tags = self._create_tags(params, "launch-template")
        if any(t["LaunchTemplateName"] == params["LaunchTemplateName"] for t in self.launch_templates):
            raise AWSError("InvalidLaunchTemplateName.AlreadyExistsException", "template name taken")
        template = {
            "LaunchTemplateId": self._id("lt"),
            "LaunchTemplateName": params["LaunchTemplateName"],
            "Tags": _tags(tags),
            "Data": copy.deepcopy(params["LaunchTemplateData"]),
        }
        self.launch_templates.append(template)
        return {"LaunchTemplate": {k: v for k, v in template.items() if k != "Data"}}

    def _CreateFleet(self, params: dict[str, Any]) -> dict[str, Any]:
        if self.fleet_call_error is not None:
            raise AWSError(self.fleet_call_error)
        for resource in ("fleet", "instance", "volume"):
            self._create_tags(params, resource)
        instance_tags = self._create_tags(params, "instance")
        assert params["Type"] == "instant"
        assert params["TargetCapacitySpecification"]["TotalTargetCapacity"] == 1
        lifecycle = params["TargetCapacitySpecification"]["DefaultTargetCapacityType"]
        [config] = params["LaunchTemplateConfigs"]
        spec = config["LaunchTemplateSpecification"]
        [template] = [t for t in self.launch_templates if t["LaunchTemplateId"] == spec["LaunchTemplateId"]]
        # PassOnlyTheServerRoleToEc2: iam:PassRole on cassini-fleet-server
        # alone, so a launch with any other instance profile is refused.
        profile = template["Data"].get("IamInstanceProfile")
        if profile is not None and profile != {"Name": SERVER_PROFILE}:
            raise AWSError("UnauthorizedOperation", f"iam:PassRole is not allowed for {profile}")
        sent = self._sent_user_data(spec)
        zone_of = {s["SubnetId"]: s["AvailabilityZone"] for s in self.subnets}
        errors = []
        overrides = sorted(config["Overrides"], key=lambda o: o.get("Priority", float("inf")))
        for override in overrides:
            zone = zone_of[override["SubnetId"]]
            code = self.refuse.get((lifecycle, override["InstanceType"], zone))
            described = {
                "LaunchTemplateSpecification": {"LaunchTemplateId": template["LaunchTemplateId"], "Version": "1"},
                "Overrides": {"InstanceType": override["InstanceType"], "SubnetId": override["SubnetId"]},
            }
            if code is not None:
                errors.append(
                    {
                        "LaunchTemplateAndOverrides": described,
                        "Lifecycle": lifecycle,
                        "ErrorCode": code,
                        "ErrorMessage": f"{code} for {override['InstanceType']} in {zone}",
                    }
                )
                continue
            instance_id = self._id("i")
            instance: dict[str, Any] = {
                "InstanceId": instance_id,
                "InstanceType": override["InstanceType"],
                "LaunchTime": datetime.now(timezone.utc),
                "Placement": {"AvailabilityZone": zone},
                "State": {"Code": 0, "Name": "pending"},
                "Tags": _tags(instance_tags),
                "SecurityGroups": [{"GroupId": g} for g in template["Data"].get("SecurityGroupIds", ())],
            }
            if lifecycle == "spot":
                instance["InstanceLifecycle"] = "spot"
            self.instances[instance_id] = instance
            self.shutdown_behavior[instance_id] = template["Data"].get("InstanceInitiatedShutdownBehavior", "stop")
            self.lifecycle[instance_id] = lifecycle
            if sent is not None:
                self.user_data[instance_id] = sent
            if self.guest is not None:
                self._guests[instance_id] = list(self.guest)
            return {
                "FleetId": self._id("fleet"),
                "Errors": errors,
                "Instances": [
                    {
                        "LaunchTemplateAndOverrides": described,
                        "Lifecycle": lifecycle,
                        "InstanceIds": [instance_id],
                        "InstanceType": override["InstanceType"],
                        "AvailabilityZone": zone,
                        "SubnetId": override["SubnetId"],
                    }
                ],
            }
        return {"FleetId": self._id("fleet"), "Errors": errors, "Instances": []}

    @staticmethod
    def _sent_user_data(spec: dict[str, Any]) -> str | None:
        """The cloud-init a launch carries, as the instance's cloud-init
        reads it. EC2 refuses more than 16 KB "in raw form, before it is
        base64-encoded" (ec2 model FleetLaunchTemplateSpecificationRequest
        .LaunchTemplateSpecificationUserData). The adapter sends every one
        gzip-compressed (cassini-9rx5.39), which cloud-init decompresses
        (cloud-init 24.4 user_data.py:381, `util.decomp_gzip`); one that is
        not fails the test, not the launch."""
        encoded = spec.get("LaunchTemplateSpecificationUserData")
        if encoded is None:
            return None
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > 16 * 1024:
            raise AWSError("InvalidParameterValue", f"user data is {len(raw)} bytes, over 16 KB")
        assert raw[:2] == b"\x1f\x8b", "the adapter sent user data that is not gzip-compressed"
        return gzip.decompress(raw).decode()

    def _TerminateInstances(self, params: dict[str, Any]) -> dict[str, Any]:
        missing = [i for i in params["InstanceIds"] if i not in self.instances or i in self.terminate_not_found]
        if missing:
            raise AWSError("InvalidInstanceID.NotFound", f"The instance ID '{missing[0]}' does not exist")
        changes = []
        for instance_id in params["InstanceIds"]:
            instance = self.instances[instance_id]
            if _tag_map(instance["Tags"]).get("Project") != "cassini-fleet":
                raise AWSError("UnauthorizedOperation", "not a fleet instance")
            previous = dict(instance["State"])
            # The images taken of it, in the state each was in when it went.
            self.images_at_terminate[instance_id] = [
                i["State"] for i in self.images if i.get("SourceInstanceId") == instance_id
            ]
            instance["State"] = {"Code": 48, "Name": "terminated"}
            self._guests.pop(instance_id, None)
            changes.append(
                {"InstanceId": instance_id, "PreviousState": previous, "CurrentState": dict(instance["State"])}
            )
        return {"TerminatingInstances": changes}

    def _tagged_resource(self, resource_id: str) -> dict[str, Any]:
        if resource_id not in self.instances:
            raise AWSError("InvalidInstanceID.NotFound", f"The instance ID '{resource_id}' does not exist")
        instance = self.instances[resource_id]
        if _tag_map(instance["Tags"]).get("Project") != "cassini-fleet":
            raise AWSError("UnauthorizedOperation", "not a fleet resource")
        return instance

    def _CreateTags(self, params: dict[str, Any]) -> dict[str, Any]:
        if any(t["Key"] == "Project" for t in params["Tags"]):
            raise AWSError("UnauthorizedOperation", "KeepTheProjectTag")
        for resource_id in params["Resources"]:
            instance = self._tagged_resource(resource_id)
            tags = _tag_map(instance["Tags"])
            tags.update(_tag_map(params["Tags"]))
            instance["Tags"] = _tags(tags)
        return {}

    def _DeleteTags(self, params: dict[str, Any]) -> dict[str, Any]:
        keys = [t["Key"] for t in params.get("Tags") or ()]
        if "Project" in keys:
            raise AWSError("UnauthorizedOperation", "KeepTheProjectTag")
        for resource_id in params["Resources"]:
            instance = self._tagged_resource(resource_id)
            # The DeleteTags doc: "If you omit this parameter, we delete all
            # user-defined tags for the specified resources."
            kept = {k: v for k, v in _tag_map(instance["Tags"]).items() if params.get("Tags") and k not in keys}
            instance["Tags"] = _tags(kept)
        return {}

    # --- EC2: images (cassini-9rx5.16) ----------------------------------------

    def _CreateImage(self, params: dict[str, Any]) -> dict[str, Any]:
        """ImageOnlyFleetInstancesAndVolumes: only an instance carrying
        Project=cassini-fleet may be imaged. CreateTaggedSecurityGroupsTemplatesAndImages:
        the image and its snapshots must be tagged Project at the create."""
        instance = self._tagged_resource(params["InstanceId"])
        # What the instance was when it was imaged, for a test to read.
        self.imaged_in_state[params["InstanceId"]] = (
            instance["State"]["Name"],
            (instance.get("StateReason") or {}).get("Code"),
        )
        image_tags = self._create_tags(params, "image")
        snapshot_tags = self._create_tags(params, "snapshot")
        name = params["Name"]
        if not re.fullmatch(r"[A-Za-z0-9()\[\] ./'@_-]{3,128}", name):
            raise AWSError("InvalidAMIName.Malformed", f"AMI name {name!r} is malformed")
        if any(i["Name"] == name and i["State"] != "deregistered" for i in self.images):
            raise AWSError("InvalidAMIName.Duplicate", f"AMI name {name} is already in use")
        snapshot_id = self._id("snap")
        self.snapshots[snapshot_id] = {"SnapshotId": snapshot_id, "Tags": _tags(snapshot_tags)}
        image_id = self._id("ami")
        self.images.append(
            {
                "ImageId": image_id,
                "Name": name,
                "Description": params.get("Description", ""),
                "OwnerId": ACCOUNT,
                "RootDeviceName": "/dev/sda1",
                # A minute apart, the first at 10:00, so a second image of a
                # pool is the newer one.
                "CreationDate": (
                    datetime(2026, 11, 22, 10, 0, tzinfo=timezone.utc) + timedelta(minutes=next(self._image_minutes))
                ).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "State": "pending",
                "Tags": _tags(image_tags),
                "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"SnapshotId": snapshot_id}}],
                "SourceInstanceId": instance["InstanceId"],
            }
        )
        return {"ImageId": image_id}

    def _DeregisterImage(self, params: dict[str, Any]) -> dict[str, Any]:
        """ChangeOnlyFleetResources: DeregisterImage and DeleteSnapshot only
        on resources carrying Project=cassini-fleet."""
        found = [i for i in self.images if i["ImageId"] == params["ImageId"] and i["State"] != "deregistered"]
        if not found:
            raise AWSError("InvalidAMIID.NotFound", f"The image id '[{params['ImageId']}]' does not exist")
        [image] = found
        if _tag_map(image["Tags"]).get("Project") != "cassini-fleet":
            raise AWSError("UnauthorizedOperation", "not a fleet image")
        image["State"] = "deregistered"
        results = []
        if params.get("DeleteAssociatedSnapshots"):
            for mapping in image.get("BlockDeviceMappings") or ():
                snapshot_id = mapping["Ebs"]["SnapshotId"]
                code = self.snapshot_delete_codes.get(snapshot_id, "success")
                if code == "success":
                    del self.snapshots[snapshot_id]
                results.append({"SnapshotId": snapshot_id, "ReturnCode": code})
        return {"Return": True, "DeleteSnapshotResults": results}


# --- fixtures -----------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_aws_configuration_of_the_developer(request, tmp_path, monkeypatch):
    """No test but the live one sees ~/.aws or the developer's AWS_* settings."""
    if request.node.get_closest_marker("network"):
        return
    for var in [v for v in os.environ if v.startswith("AWS_")]:
        monkeypatch.delenv(var)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-aws-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-aws-credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture
def account():
    return FakeAWS()


def _clients(account: FakeAWS) -> tuple[Any, Any]:
    session = botocore.session.get_session()
    keys = {"region_name": REGION, "aws_access_key_id": "AKIATESTING", "aws_secret_access_key": "testing"}
    return account.attach(session.create_client("ec2", **keys)), account.attach(session.create_client("ssm", **keys))


def _provider(account: FakeAWS, **options: Any) -> Any:
    from cassini.fleet import aws

    ec2, ssm = _clients(account)
    return aws.AwsProvider(ec2, ssm, **options)


@pytest.fixture
def spot(account):
    return _provider(account, market="spot")


@pytest.fixture
def on_demand(account):
    return _provider(account, market="on-demand")


def _request(**overrides: Any) -> ServerRequest:
    fields: dict[str, Any] = {
        "name": "burst-1",
        "server_types": TYPES,
        "locations": ZONES,
        "image": UBUNTU_SSM,
        "labels": FLEET_LABELS,
        "user_data": "#cloud-config\nhostname: burst-1\n",
    }
    fields.update(overrides)
    return ServerRequest(**fields)


def _fleet_request(account: FakeAWS) -> dict[str, Any]:
    [params] = account.made("CreateFleet")
    return params


# --- listing ------------------------------------------------------------------


def test_listing_filters_by_the_fleet_tag_and_reads_every_page(account, spot):
    """The selector's labels are EC2 tags, asked for by filter, and only
    instances that also carry Project=cassini-fleet are the fleet's. Four
    fleet instances need two pages. A terminated one is listed too, as gone:
    EC2 keeps it listed for a while, and that listing is the one positive
    witness that it is gone (cassini-2i57.23, the page's AWS `gone` row)."""
    for name in ("burst-1", "burst-2", "burst-3"):
        account.add_instance(name, {**REQUIRED_TAGS, **FLEET_LABELS})
    account.add_instance("burst-0", {**REQUIRED_TAGS, **FLEET_LABELS}, state="terminated")
    account.add_instance("ci-runner", {"Project": "other", **FLEET_LABELS})
    account.add_instance("baker", {**REQUIRED_TAGS, FLEET_LABEL: "image-build"})

    servers = spot.list_servers(f"{EPHEMERAL_SELECTOR},{POOL_LABEL}=burst")

    assert sorted((s.name, s.reported) for s in servers) == [
        ("burst-0", Reported.GONE),
        ("burst-1", Reported.ACTIVE),
        ("burst-2", Reported.ACTIVE),
        ("burst-3", Reported.ACTIVE),
    ]
    pages = account.made("DescribeInstances")
    assert len(pages) == 2
    filters = {f["Name"]: f["Values"] for f in pages[0]["Filters"]}
    assert filters["tag:Project"] == ["cassini-fleet"]
    assert filters[f"tag:{FLEET_LABEL}"] == ["ephemeral"]
    assert filters[f"tag:{POOL_LABEL}"] == ["burst"]
    assert "terminated" in filters["instance-state-name"]


def test_a_listed_server_carries_its_ec2_facts_and_only_the_fleet_labels(account, spot):
    """Project, Owner and Name are the account's bookkeeping, and aws:* tags
    are EC2's own; none of them is a fleet label, so none can be handed back
    to set_labels and refused there."""
    instance_id = account.add_instance(
        "burst-1", {**REQUIRED_TAGS, **FLEET_LABELS, "cassini.busy-at": "1795000000", "aws:ec2:fleet-id": "fleet-1"}
    )

    [server] = spot.list_servers(EPHEMERAL_SELECTOR)

    assert server.id == instance_id
    assert (server.name, server.server_type, server.location) == ("burst-1", TYPES[0], ZONES[1])
    assert server.status == "running"
    assert server.created_at == datetime(2026, 11, 22, 9, 0, tzinfo=timezone.utc)
    assert server.ipv4 == "3.120.0.10"
    assert dict(server.labels) == {**FLEET_LABELS, "cassini.busy-at": "1795000000"}
    assert server.hourly_price_eur is None


def test_a_spot_instance_reclaimed_by_aws_is_listed_as_reclaimed(account, spot):
    """AWS taking back spot capacity is not the server failing, and not a
    test failing on it: the listing says which it was. The reclaim is a
    witness beside EC2's state, which the adapter maps on its own row
    (cassini-2i57.23): shutting-down is deleting, terminated is gone, and
    `status` keeps EC2's own word. A terminated spot instance reads
    reclaimed too, where the listing used to drop it."""
    tags = {**REQUIRED_TAGS, **FLEET_LABELS}
    spot_reason = "Server.SpotInstanceTermination"
    account.add_instance("burst-1", tags, state="shutting-down", reason=spot_reason, lifecycle="spot")
    account.add_instance("burst-2", tags, state="shutting-down")
    account.add_instance("burst-3", tags, state="terminated", reason=spot_reason, lifecycle="spot")
    account.add_instance("burst-4", tags, state="stopped", reason="Server.SpotInstanceShutdown", lifecycle="spot")

    listed = {s.name: (s.status, s.reported, s.reclaimed) for s in spot.list_servers(EPHEMERAL_SELECTOR)}

    assert listed == {
        "burst-1": ("shutting-down", Reported.DELETING, True),
        "burst-2": ("shutting-down", Reported.DELETING, False),
        "burst-3": ("terminated", Reported.GONE, True),
        "burst-4": ("stopped", Reported.OFF, True),
    }


@pytest.mark.parametrize("selector", ["cassini.fleet!=ephemeral", "!cassini.fleet", "cassini.fleet"])
def test_a_selector_term_ec2_cannot_filter_on_is_refused(account, spot, selector):
    """EC2 filters match tag values; the adapter sends the `k=v` terms the
    fleet uses and refuses any other form rather than listing too much."""
    with pytest.raises(ProviderError, match="selector"):
        spot.list_servers(selector)
    assert account.calls == []


# --- create ---------------------------------------------------------------------


def test_every_create_carries_the_project_and_owner_tags(account, spot):
    """The first server in an empty account creates the security group, the
    launch template, and the fleet with its instance and volume. The IAM
    policy refuses each one untagged; every one carries both tags, and the
    instance carries the fleet labels and its name too."""
    server = spot.create_server(_request())

    creates = {name: params for name, params in account.calls if name.startswith("Create")}
    assert set(creates) == {"CreateSecurityGroup", "CreateLaunchTemplate", "CreateFleet"}
    tagged: dict[str, dict[str, str]] = {}
    for params in creates.values():
        for spec in params["TagSpecifications"]:
            tagged[spec["ResourceType"]] = _tag_map(spec["Tags"])
    assert set(tagged) == {"security-group", "launch-template", "fleet", "instance", "volume"}
    for resource, tags in tagged.items():
        assert {k: tags.get(k) for k in REQUIRED_TAGS} == REQUIRED_TAGS, resource
    assert tagged["instance"] == {**REQUIRED_TAGS, **FLEET_LABELS, "Name": "burst-1"}
    assert account.instance_tags(server.id) == {**REQUIRED_TAGS, **FLEET_LABELS, "Name": "burst-1"}


def test_a_server_is_asked_for_as_one_instant_spot_fleet_over_every_type_and_zone(account, spot):
    """One synchronous CreateFleet: every instance type in every requested
    zone's default subnet, the pool's first type preferred, spot capacity
    chosen for the least chance of interruption."""
    spot.create_server(_request())

    params = _fleet_request(account)
    assert params["Type"] == "instant"
    assert params["TargetCapacitySpecification"] == {"TotalTargetCapacity": 1, "DefaultTargetCapacityType": "spot"}
    assert params["SpotOptions"]["AllocationStrategy"] == "capacity-optimized-prioritized"
    assert params["SpotOptions"]["InstanceInterruptionBehavior"] == "terminate"
    [config] = params["LaunchTemplateConfigs"]
    pairs = [(o["InstanceType"], o["SubnetId"], o["Priority"]) for o in config["Overrides"]]
    assert pairs == [
        (instance_type, f"subnet-{zone[-1]}", float(rank)) for rank, instance_type in enumerate(TYPES) for zone in ZONES
    ]


def test_the_server_boots_ubuntu_with_a_fast_gp3_root_and_its_cloud_init(account):
    """The AMI comes from the pool's SSM parameter, the root volume is gp3
    sized for the pool with raised throughput and deleted with the server,
    and the cloud-init reaches the instance byte for byte once cloud-init
    has decompressed it: the adapter sends it gzip-compressed
    (cassini-9rx5.39), and FakeAWS refuses one that is not. No override
    sets metadata options: the launch template's hold, metadata tags
    included, which an override's FleetInstanceMetadataOptionsRequest has
    no member for."""
    provider = _provider(account, market="spot", root_volume_gb=600, root_throughput_mibps=500, root_iops=6000)
    user_data = "#cloud-config\nhostname: burst-1\nruncmd:\n  - [tailscale, up]\n"

    server = provider.create_server(_request(user_data=user_data))

    [config] = _fleet_request(account)["LaunchTemplateConfigs"]
    sent = base64.b64decode(config["LaunchTemplateSpecification"]["LaunchTemplateSpecificationUserData"])
    assert sent[:2] == b"\x1f\x8b"
    assert gzip.decompress(sent).decode() == user_data == account.user_data[server.id]
    for override in config["Overrides"]:
        assert override["ImageId"] == UBUNTU_AMI
        assert override["BlockDeviceMappings"] == [
            {
                "DeviceName": "/dev/sda1",
                "Ebs": {
                    "VolumeType": "gp3",
                    "VolumeSize": 600,
                    "Throughput": 500,
                    "Iops": 6000,
                    "DeleteOnTermination": True,
                },
            }
        ]
        assert "MetadataOptions" not in override
    assert [p["Name"] for p in account.made("GetParameter")] == [UBUNTU_SSM]


def test_the_launch_template_terminates_on_shutdown_shows_tags_to_the_server_and_carries_its_role(account, spot):
    """The idle guard powers an idle instance off when the controller has
    stopped (cassini-9rx5.29). The template makes that power-off a
    termination, so the 600 GB gp3 root stops billing with the instance
    instead of staying on as a stopped instance's volume. It requires IMDSv2
    and shows the instance's own tags to it through the metadata service,
    which is how the guard reads cassini.seen-at and cassini.busy-at without
    a credential. The instance profile is the one role the user may pass."""
    server = spot.create_server(_request())

    [group] = account.security_groups
    [template] = account.launch_templates
    assert template["Data"] == {
        "SecurityGroupIds": [group["GroupId"]],
        "IamInstanceProfile": {"Name": SERVER_PROFILE},
        "InstanceInitiatedShutdownBehavior": "terminate",
        "MetadataOptions": {
            "HttpTokens": "required",
            "HttpEndpoint": "enabled",
            "HttpPutResponseHopLimit": 1,
            "InstanceMetadataTags": "enabled",
        },
    }
    [config] = _fleet_request(account)["LaunchTemplateConfigs"]
    assert config["LaunchTemplateSpecification"]["LaunchTemplateId"] == template["LaunchTemplateId"]
    assert server.id in account.instances


def test_a_template_made_with_older_data_is_left_alone_and_a_new_one_is_made(account, spot):
    """A template's data is fixed once made, and the account still holds the
    one made before the shutdown behavior and metadata tags (named after the
    group alone). Its name carries a hash of its data, so changed data is a
    new name: the old template is never found, so never launched from."""
    spot.create_server(_request())
    [group] = account.security_groups
    [current] = account.launch_templates
    account.launch_templates.insert(
        0,
        {
            "LaunchTemplateId": "lt-0older00000000001",
            "LaunchTemplateName": f"cassini-fleet-{group['GroupId']}",
            "Tags": _tags(REQUIRED_TAGS),
            "Data": {"SecurityGroupIds": [group["GroupId"]]},
        },
    )

    spot.create_server(_request(name="burst-2"))

    assert len(account.launch_templates) == 2
    used = {
        c["LaunchTemplateConfigs"][0]["LaunchTemplateSpecification"]["LaunchTemplateId"]
        for c in account.made("CreateFleet")
    }
    assert used == {current["LaunchTemplateId"]}
    assert current["LaunchTemplateName"] != f"cassini-fleet-{group['GroupId']}"
    assert current["LaunchTemplateName"].startswith("cassini-fleet-")


def test_the_rendered_cloud_init_reaches_ec2_whole(account, spot, tmp_path):
    """The user_data the service renders, with the server's own name as its
    tailnet hostname and the auth key it joins with, is what EC2 boots. A
    placeholder key, and a placeholder fleet key beside it; the owner's
    never enter a test."""
    from cassini.fleet import service
    from cassini.fleet.domain import AwsOptions, Market, Pool, Provider
    from tests import fleet_keys

    keys = fleet_keys.write_placeholders(tmp_path)
    key = fleet_keys.AUTHKEY
    pool = Pool(
        name="burst",
        max_servers=1,
        runs_per_server=2,
        server_types=TYPES,
        locations=ZONES,
        image=UBUNTU_SSM,
        provider=Provider.AWS,
        aws=AwsOptions(profile="cassini-fleet", market=Market.SPOT),
        tailscale_authkey_file=str(keys / "authkey"),
        identity_file=str(keys / "fleet-key"),
    )
    user_data = service.user_data(pool, "burst-1")

    spot.create_server(_request(user_data=user_data))

    [config] = _fleet_request(account)["LaunchTemplateConfigs"]
    compressed = base64.b64decode(config["LaunchTemplateSpecification"]["LaunchTemplateSpecificationUserData"])
    sent = gzip.decompress(compressed).decode()
    assert sent == user_data
    assert "hostname: burst-1" in sent.splitlines() and sent.count(key) == 1
    # Gzip-compressed (cassini-9rx5.39): inside EC2's 16 KB with the 4 KiB
    # of room every render keeps (tests/test_fleet_cloud_init.py), where the
    # raw text, near twice that limit since the idle guard reads its box
    # before it deletes it (cassini-2i57.60), would not fit at all.
    assert len(compressed) <= 16 * 1024 - 4 * 1024 < 16 * 1024 < len(user_data.encode())


def test_the_security_group_admits_udp_41641_alone_in_the_default_vpc(account, spot):
    """Fleet servers are reached over Tailscale only. The one inbound rule is
    the port Tailscale makes direct connections on, so rsync traffic does not
    relay through DERP; nothing over TCP, ssh included."""
    server = spot.create_server(_request())

    [group] = account.security_groups
    assert group["VpcId"] == "vpc-a4a759cd"
    assert group["IpPermissions"] == [
        {"IpProtocol": "udp", "FromPort": 41641, "ToPort": 41641, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}
    ]
    [template] = account.launch_templates
    assert template["Data"]["SecurityGroupIds"] == [group["GroupId"]]
    assert account.instances[server.id]["SecurityGroups"] == [{"GroupId": group["GroupId"]}]


def test_a_second_server_reuses_the_security_group_and_launch_template(account, spot):
    spot.create_server(_request())
    spot.create_server(_request(name="burst-2"))

    assert len(account.security_groups) == 1
    assert len(account.launch_templates) == 1
    assert len(account.made("CreateFleet")) == 2


def test_a_security_group_missing_its_rule_gets_it_back(account, spot):
    """A group left without its rule, by a create interrupted between the two
    calls, is repaired rather than used as is: a server behind it would never
    take a direct Tailscale connection."""
    spot.create_server(_request())
    account.security_groups[0]["IpPermissions"] = []

    spot.create_server(_request(name="burst-2"))

    assert len(account.security_groups) == 1
    assert account.security_groups[0]["IpPermissions"][0]["FromPort"] == 41641


def test_the_created_server_is_returned_in_fleet_terms(account, spot):
    before = datetime.now(timezone.utc)
    server = spot.create_server(_request())

    assert server.id in account.instances
    assert (server.name, server.server_type, server.location) == ("burst-1", TYPES[0], ZONES[0])
    assert server.status == "pending"
    assert dict(server.labels) == FLEET_LABELS
    assert before - timedelta(seconds=1) <= server.created_at <= datetime.now(timezone.utc) + timedelta(seconds=1)
    assert [s.id for s in spot.list_servers(EPHEMERAL_SELECTOR)] == [server.id]


def test_insufficient_spot_capacity_falls_through_to_the_on_demand_pool(account, spot, on_demand):
    """No spot capacity for any type in any zone is OutOfCapacity, the one
    refusal that sends placement on to the next pool (cassini-9rx5.18), and
    the message names each refused pair. The on-demand pool, the last
    resort, then serves the same request."""
    for instance_type, zone in itertools.product(TYPES, ZONES):
        account.refuse[("spot", instance_type, zone)] = "InsufficientInstanceCapacity"

    with pytest.raises(OutOfCapacity) as caught:
        spot.create_server(_request())

    for instance_type in TYPES:
        assert instance_type in str(caught.value)
    assert account.instances == {}

    server = on_demand.create_server(_request())

    params = account.made("CreateFleet")[-1]
    assert params["TargetCapacitySpecification"]["DefaultTargetCapacityType"] == "on-demand"
    assert params["OnDemandOptions"]["AllocationStrategy"] == "prioritized"
    assert "SpotOptions" not in params
    assert "InstanceLifecycle" not in account.instances[server.id]


def test_a_spot_pair_without_capacity_gives_way_to_the_next_one(account, spot):
    account.refuse[("spot", TYPES[0], ZONES[0])] = "InsufficientInstanceCapacity"

    server = spot.create_server(_request())

    assert (server.server_type, server.location) == (TYPES[0], ZONES[1])
    assert account.instances[server.id]["InstanceLifecycle"] == "spot"


def test_a_launch_refusal_that_is_not_about_capacity_is_a_provider_error(account, spot):
    """A bad AMI or an exhausted quota fails every pair the same way, and
    calling it OutOfCapacity would hide a configuration error."""
    for instance_type, zone in itertools.product(TYPES, ZONES):
        account.refuse[("spot", instance_type, zone)] = "InvalidParameterValue"

    with pytest.raises(ProviderError) as caught:
        spot.create_server(_request())

    assert not isinstance(caught.value, OutOfCapacity)
    assert "InvalidParameterValue" in str(caught.value)


def test_a_refused_fleet_call_is_a_provider_error(account, spot):
    account.fleet_call_error = "UnauthorizedOperation"

    with pytest.raises(ProviderError) as caught:
        spot.create_server(_request())

    assert not isinstance(caught.value, OutOfCapacity)
    assert "UnauthorizedOperation" in str(caught.value)


def test_a_name_already_live_is_refused_not_duplicated(account, spot):
    """EC2 lets two instances share a Name; the fleet cannot, since the name
    is the server's tailnet hostname and its ssh alias. A retried create is
    told to list the servers instead."""
    account.add_instance("burst-1", {**REQUIRED_TAGS, **FLEET_LABELS})

    with pytest.raises(ProviderError, match="already"):
        spot.create_server(_request())

    assert account.made("CreateFleet") == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"server_types": ()},
        {"locations": ()},
        {"ssh_keys": ("maintainer",)},
        {"firewalls": ("fleet-ssh",)},
        {"ipv6": True},
        {"user_data": "#cloud-config\n# " + _INCOMPRESSIBLE},
    ],
    ids=["no-types", "no-zones", "key-pair", "firewall", "ipv6", "user-data-over-16k-gzipped"],
)
def test_a_request_ec2_cannot_honor_is_refused_before_anything_is_created(account, spot, overrides):
    """No pair to try is not OutOfCapacity. A key pair would need a resource
    the IAM policy does not grant (the cloud-init authorizes the key), the
    security group is the adapter's own, the default VPC has no IPv6, and
    EC2 takes 16 KB of user data at most, counted as sent: gzip-compressed
    (cassini-9rx5.39)."""
    with pytest.raises(ProviderError) as caught:
        spot.create_server(_request(**overrides))

    assert not isinstance(caught.value, OutOfCapacity)
    assert [name for name, _ in account.calls if name.startswith("Create")] == []


def test_user_data_over_16k_raw_that_compresses_under_it_is_sent(account, spot):
    """EC2's limit applies to what it receives, and the adapter sends the
    cloud-init gzip-compressed (cassini-9rx5.39): a builder's 15.6 KB of
    cloud-init, or more, fits."""
    user_data = "#cloud-config\n" + "# a comment line cloud-init ignores\n" * 1000
    assert len(user_data.encode()) > 16 * 1024

    server = spot.create_server(_request(user_data=user_data))

    assert account.user_data[server.id] == user_data


def test_a_zone_without_a_default_subnet_is_refused_by_name(account, spot):
    with pytest.raises(ProviderError, match="hel1"):
        spot.create_server(_request(locations=("eu-central-1a", "hel1")))

    assert account.made("CreateFleet") == []


@pytest.mark.parametrize("image", ["ami-0ubuntu2404000001", "cassini-box"])
def test_an_image_is_an_ami_id_or_the_newest_fleet_image_of_that_description(account, spot, image):
    """A baked image is found by description among the account's own images
    that carry the Project tag, newest first, the way the Hetzner adapter
    finds a snapshot. By description, not name (cassini-9rx5.39): EC2
    refuses a second AMI of the same name, so every bake names its own
    and describes it as the pool's `image`."""
    for ami, created in [("ami-0box00000000000old", "2026-11-01"), ("ami-0box00000000000new", "2026-11-20")]:
        account.images.append(
            {
                "ImageId": ami,
                "Name": f"cassini-box {created} {ami}",
                "Description": "cassini-box",
                "OwnerId": ACCOUNT,
                "RootDeviceName": "/dev/xvda",
                "CreationDate": f"{created}T00:00:00.000Z",
                "State": "available",
                "Tags": _tags(REQUIRED_TAGS),
            }
        )

    spot.create_server(_request(image=image))

    [config] = _fleet_request(account)["LaunchTemplateConfigs"]
    expected = (UBUNTU_AMI, "/dev/sda1") if image.startswith("ami-") else ("ami-0box00000000000new", "/dev/xvda")
    sent = {(o["ImageId"], o["BlockDeviceMappings"][0]["DeviceName"]) for o in config["Overrides"]}
    assert sent == {expected}


@pytest.mark.parametrize("image", ["no-such-image", "/aws/service/canonical/nothing-here"])
def test_an_image_that_resolves_to_nothing_is_refused_by_name(account, spot, image):
    with pytest.raises(ProviderError, match=image):
        spot.create_server(_request(image=image))

    assert account.made("CreateFleet") == []


# --- labels -----------------------------------------------------------------------


def test_set_labels_replaces_the_fleet_labels_and_leaves_the_account_tags(account, spot):
    """The label map is replaced: a new value is written, a dropped key is
    removed. Project, Owner and Name stay, and Project is never named, which
    the IAM policy would refuse outside a create."""
    instance_id = account.add_instance("burst-1", {**REQUIRED_TAGS, **FLEET_LABELS, "cassini.seen-at": "1795000000"})

    server = spot.set_labels(instance_id, {**FLEET_LABELS, "cassini.busy-at": "1795000100"})

    assert dict(server.labels) == {**FLEET_LABELS, "cassini.busy-at": "1795000100"}
    assert account.instance_tags(instance_id) == {
        **REQUIRED_TAGS,
        **FLEET_LABELS,
        "Name": "burst-1",
        "cassini.busy-at": "1795000100",
    }


def test_set_labels_that_removes_nothing_never_calls_delete_tags(account, spot):
    """DeleteTags with no keys deletes every user tag, Project included, and
    the instance would then be out of the policy's reach for good."""
    instance_id = account.add_instance("burst-1", {**REQUIRED_TAGS, **FLEET_LABELS})

    spot.set_labels(instance_id, {**FLEET_LABELS, "cassini.busy-at": "1795000100"})

    assert account.made("DeleteTags") == []
    assert account.instance_tags(instance_id)["Project"] == "cassini-fleet"


@pytest.mark.parametrize("key", ["Project", "Owner", "Name", "aws:ec2:fleet-id"])
def test_set_labels_refuses_a_key_that_is_not_a_fleet_label(account, spot, key):
    instance_id = account.add_instance("burst-1", {**REQUIRED_TAGS, **FLEET_LABELS})

    with pytest.raises(ProviderError, match=key):
        spot.set_labels(instance_id, {**FLEET_LABELS, key: "x"})

    assert account.made("CreateTags") == [] and account.made("DeleteTags") == []


def test_set_labels_on_a_missing_server_is_a_provider_error(account, spot):
    with pytest.raises(ProviderError):
        spot.set_labels("i-0123456789abcdef0", FLEET_LABELS)


# --- delete -------------------------------------------------------------------------


def test_deleting_a_server_terminates_it_and_deleting_it_again_succeeds(account, spot):
    """Termination, not a stop: EC2 bills a stopped instance's volume. A
    second delete is the end state the caller asked for: EC2's terminate is
    idempotent."""
    instance_id = account.add_instance("burst-1", {**REQUIRED_TAGS, **FLEET_LABELS})

    spot.delete_server(condemned(instance_id))
    spot.delete_server(condemned(instance_id))

    assert account.instances[instance_id]["State"]["Name"] == "terminated"
    assert [p["InstanceIds"] for p in account.made("TerminateInstances")] == [[instance_id], [instance_id]]
    assert [(s.id, s.reported) for s in spot.list_servers(EPHEMERAL_SELECTOR)] == [(instance_id, Reported.GONE)]


def test_deleting_an_instance_outside_the_fleet_is_a_provider_error(account, spot):
    instance_id = account.add_instance("dolt-backup", {"Project": "beads"})

    with pytest.raises(ProviderError, match="UnauthorizedOperation"):
        spot.delete_server(condemned(instance_id))


@pytest.mark.parametrize("server_id", ["101", "", "burst-1"])
def test_a_server_id_that_is_not_an_instance_id_is_a_provider_error(account, spot, server_id):
    with pytest.raises(ProviderError):
        spot.delete_server(condemned(server_id))
    assert account.calls == []


def test_delete_takes_only_what_the_gate_condemned_never_a_plain_id(account, spot):
    """cassini-2i57.9: only fleet/gate.py makes a Condemned, after it read
    the server again; an id alone is refused before any call."""
    instance_id = account.add_instance("burst-1", {**REQUIRED_TAGS, **FLEET_LABELS})

    with pytest.raises(TypeError):
        spot.delete_server(instance_id)

    assert account.calls == [] and account.instances[instance_id]["State"]["Name"] == "running"


# --- InvalidInstanceID.NotFound on a terminate is not "done" (cassini-2i57.9) -------
#
# The EC2 eventual-consistency page: NotFound after TerminateInstances "does not
# mean that the instance is or will be terminated". So the adapter asks
# DescribeInstances, and only a positive witness is done: the instance listed
# shutting-down or terminated, or NotFound by id for one created over an hour
# ago (docs/architecture/fleet-state.md, "Provider mapping").


def test_a_terminate_that_answers_not_found_for_a_running_instance_is_not_done(account, spot):
    instance_id = account.add_instance("burst-1", {**REQUIRED_TAGS, **FLEET_LABELS})
    account.terminate_not_found.add(instance_id)

    with pytest.raises(ProviderError, match="running"):
        spot.delete_server(condemned(instance_id))

    assert account.made("DescribeInstances"), "the adapter took NotFound as done without asking"


def test_a_terminate_that_answers_not_found_for_a_terminating_instance_is_done(account, spot):
    instance_id = account.add_instance("burst-1", {**REQUIRED_TAGS, **FLEET_LABELS}, state="shutting-down")
    account.terminate_not_found.add(instance_id)

    spot.delete_server(condemned(instance_id))

    assert account.made("DescribeInstances")


def test_not_found_twice_is_a_witness_only_for_an_instance_over_an_hour_old(account, spot):
    old = condemned("i-0fffffffffffffff0", created=datetime.now(timezone.utc) - timedelta(hours=2))
    young = condemned("i-0ffffffffffffffe0", created=datetime.now(timezone.utc) - timedelta(minutes=5))

    spot.delete_server(old)
    with pytest.raises(ProviderError, match="not confirmed"):
        spot.delete_server(young)

    assert [p["InstanceIds"] for p in account.made("DescribeInstances")] == [[old.server_id], [young.server_id]]


# --- one server by id: the look's read of a server its listing did not return ----
#
# The page's "Observed phase": a server the listing does not return is unknown,
# not gone; the look asks the provider about it by id, and only a positive
# witness makes it gone (cassini-2i57.23).


def test_reading_a_server_by_id_returns_its_record_mapped_as_a_listing_maps_it(account, spot):
    instance_id = account.add_instance(
        "burst-1", {**REQUIRED_TAGS, **FLEET_LABELS}, state="shutting-down", reason="Server.SpotInstanceTermination"
    )

    record = spot.read_server(instance_id, datetime.now(timezone.utc) - timedelta(minutes=5))

    assert not isinstance(record, Gone)
    assert (record.id, record.status, record.reported, record.reclaimed) == (
        instance_id,
        "shutting-down",
        Reported.DELETING,
        True,
    )
    assert [p["InstanceIds"] for p in account.made("DescribeInstances")] == [[instance_id]]


def test_reading_a_terminated_instance_by_id_is_the_witness_of_gone(account, spot):
    instance_id = account.add_instance("burst-1", {**REQUIRED_TAGS, **FLEET_LABELS}, state="terminated")

    record = spot.read_server(instance_id, datetime.now(timezone.utc) - timedelta(minutes=5))

    assert not isinstance(record, Gone) and record.reported is Reported.GONE


def test_not_found_by_id_is_gone_only_for_an_instance_over_an_hour_old(account, spot):
    """EC2's eventual consistency affects an id just created, so NotFound is
    a witness only for an instance created over an hour ago; for a younger
    one, or one whose creation is not known, the answer is no witness at all,
    and the look keeps the server unknown."""
    old = spot.read_server("i-0fffffffffffffff0", datetime.now(timezone.utc) - timedelta(hours=2))

    assert isinstance(old, Gone) and old.server_id == "i-0fffffffffffffff0"
    assert "InvalidInstanceID.NotFound" in old.witness
    for created in (datetime.now(timezone.utc) - timedelta(minutes=5), None):
        with pytest.raises(ProviderError, match="not a witness"):
            spot.read_server("i-0ffffffffffffffe0", created)


def test_an_instance_its_own_os_stopped_is_off_by_itself_and_any_other_stop_is_off_alone(account, spot):
    """Every stopped instance is `off` (the page's mapping, cassini-2i57.23),
    and the bake images only one that powered itself off (cassini-9rx5.39):
    EC2 says why an instance stopped, ec2 model StateReason.Message
    `Client.InstanceInitiatedShutdown: The instance was shut down from the
    operating system of the instance`. A stop for any other reason, or for
    none EC2 gives, is off but not by itself. `stopping` has no row: unknown.
    `status` keeps EC2's own word."""
    tags = {**REQUIRED_TAGS, **FLEET_LABELS}
    account.add_instance("burst-1", tags, state="stopped", reason="Client.InstanceInitiatedShutdown")
    account.add_instance("burst-2", tags, state="stopping")
    account.add_instance("burst-3", tags, state="stopped", reason="Client.UserInitiatedShutdown")
    account.add_instance("burst-4", tags, state="stopped", reason="Server.ScheduledStop")
    account.add_instance("burst-5", tags, state="stopped")

    listed = {s.name: (s.status, s.reported, s.self_off) for s in spot.list_servers(EPHEMERAL_SELECTOR)}

    assert listed == {
        "burst-1": ("stopped", Reported.OFF, True),
        "burst-2": ("stopping", Reported.UNKNOWN, False),
        "burst-3": ("stopped", Reported.OFF, False),
        "burst-4": ("stopped", Reported.OFF, False),
        "burst-5": ("stopped", Reported.OFF, False),
    }


# --- images: the snapshot of an unreachable server (cassini-9rx5.16) ------------------

SNAPSHOT_LABELS = {FLEET_LABEL: "snapshot", POOL_LABEL: "spot", "cassini.server": "spot-1"}
SNAPSHOT_DESCRIPTION = "cassini fleet snapshot of spot-1 (server i-1) taken 2026-11-22 1000 UTC"


def test_a_snapshot_is_an_image_of_the_instance_taken_without_a_reboot_and_tagged_for_the_policy(account, spot):
    """CreateImage needs no network path to the server. The instance is not
    rebooted: the disk is taken as it is, as Hetzner takes it. The IAM
    policy admits the create only with Project on the image and on its
    snapshots (FakeAWS refuses it otherwise), and the fleet labels go on the
    image so a listing by them finds it."""
    instance_id = account.add_instance("spot-1", {**REQUIRED_TAGS, **FLEET_LABELS})

    image = spot.snapshot_server(instance_id, SNAPSHOT_DESCRIPTION, SNAPSHOT_LABELS)

    [params] = account.made("CreateImage")
    assert params["InstanceId"] == instance_id
    assert params["NoReboot"] is True
    assert params["Description"] == SNAPSHOT_DESCRIPTION
    tagged = {spec["ResourceType"]: _tag_map(spec["Tags"]) for spec in params["TagSpecifications"]}
    assert tagged == {"image": {**REQUIRED_TAGS, **SNAPSHOT_LABELS}, "snapshot": {**REQUIRED_TAGS, **SNAPSHOT_LABELS}}
    assert image.id.startswith("ami-")
    assert dict(image.labels) == SNAPSHOT_LABELS
    assert (image.description, image.ready) == (SNAPSHOT_DESCRIPTION, False)
    [snapshot] = account.snapshots.values()
    assert _tag_map(snapshot["Tags"])["Project"] == "cassini-fleet"


def test_snapshotting_an_instance_outside_the_fleet_is_refused(account, spot):
    instance_id = account.add_instance("dolt-backup", {"Project": "beads", **FLEET_LABELS})

    with pytest.raises(ProviderError, match="UnauthorizedOperation"):
        spot.snapshot_server(instance_id, SNAPSHOT_DESCRIPTION, SNAPSHOT_LABELS)

    assert [i["ImageId"] for i in account.images] == [UBUNTU_AMI]


@pytest.mark.parametrize("key", ["Project", "Owner", "aws:backup"])
def test_a_snapshot_label_that_is_not_a_fleet_label_is_refused(account, spot, key):
    instance_id = account.add_instance("spot-1", {**REQUIRED_TAGS, **FLEET_LABELS})

    with pytest.raises(ProviderError, match=key):
        spot.snapshot_server(instance_id, SNAPSHOT_DESCRIPTION, {**SNAPSHOT_LABELS, key: "x"})

    assert account.made("CreateImage") == []


def test_listing_images_finds_the_fleets_own_by_their_labels_and_says_which_are_ready(account, spot):
    """Only the account's own images carrying Project and every selector
    label; a deregistered one EC2 still shows for a while is gone."""
    first = account.add_instance("spot-1", {**REQUIRED_TAGS, **FLEET_LABELS})
    second = account.add_instance("spot-2", {**REQUIRED_TAGS, **FLEET_LABELS})
    third = account.add_instance("spot-3", {**REQUIRED_TAGS, **FLEET_LABELS})
    ready = spot.snapshot_server(first, "snapshot one", SNAPSHOT_LABELS)
    pending = spot.snapshot_server(second, "snapshot two", SNAPSHOT_LABELS)
    gone = spot.snapshot_server(third, "snapshot three", SNAPSHOT_LABELS)
    other_pool = spot.snapshot_server(third, "snapshot four", {**SNAPSHOT_LABELS, POOL_LABEL: "ondemand"})
    for image in account.images:
        if image["ImageId"] == ready.id:
            image["State"] = "available"
        if image["ImageId"] == gone.id:
            image["State"] = "deregistered"

    listed = {i.id: i for i in spot.list_images(f"{FLEET_LABEL}=snapshot,{POOL_LABEL}=spot")}

    assert set(listed) == {ready.id, pending.id}
    assert (listed[ready.id].ready, listed[pending.id].ready) == (True, False)
    assert listed[ready.id].description == "snapshot one"
    assert dict(listed[ready.id].labels) == SNAPSHOT_LABELS
    assert listed[ready.id].created_at == datetime(2026, 11, 22, 10, 0, tzinfo=timezone.utc)
    [params] = account.made("DescribeImages")
    assert params["Owners"] == ["self"]
    filters = {f["Name"]: f["Values"] for f in params["Filters"]}
    assert filters["tag:Project"] == ["cassini-fleet"]
    assert other_pool.id not in listed


@pytest.mark.parametrize(
    ("state", "ready", "failed"),
    [
        ("pending", False, False),
        ("available", True, False),
        ("failed", False, True),
        ("invalid", False, True),
        ("error", False, True),
    ],
)
def test_an_image_ec2_gave_up_on_is_failed_not_still_being_written(account, spot, state, ready, failed):
    """cassini-9rx5.20: a pending AMI is still being written, however long a
    large first EBS snapshot takes; a failed, invalid, or error one never
    will be, and reconcile must not wait on it."""
    instance_id = account.add_instance("spot-1", {**REQUIRED_TAGS, **FLEET_LABELS})
    image = spot.snapshot_server(instance_id, SNAPSHOT_DESCRIPTION, SNAPSHOT_LABELS)
    assert (image.ready, image.failed) == (False, False)
    for raw in account.images:
        if raw["ImageId"] == image.id:
            raw["State"] = state

    (listed,) = [i for i in spot.list_images(f"{FLEET_LABEL}=snapshot,{POOL_LABEL}=spot") if i.id == image.id]

    assert (listed.ready, listed.failed) == (ready, failed)


@pytest.mark.parametrize(
    ("state", "writing"),
    [
        ("pending", True),
        ("available", False),
        ("failed", False),
        ("disabled", False),
        ("transient", False),
        # A state this version does not know.
        ("frozen", False),
    ],
)
def test_only_a_pending_ami_is_being_written(account, spot, state, writing):
    """cassini-2i57.27 review: the fleet ages out only an image the provider
    says it is still writing. An AMI an operator disabled, one EC2 holds
    `transient`, or one in a state this version cannot read is neither
    ready, being written, nor failed, so no deadline ever deletes it."""
    instance_id = account.add_instance("spot-1", {**REQUIRED_TAGS, **FLEET_LABELS})
    image = spot.snapshot_server(instance_id, SNAPSHOT_DESCRIPTION, SNAPSHOT_LABELS)
    assert image.writing is True
    for raw in account.images:
        if raw["ImageId"] == image.id:
            raw["State"] = state

    (listed,) = [i for i in spot.list_images(f"{FLEET_LABEL}=snapshot,{POOL_LABEL}=spot") if i.id == image.id]

    assert listed.writing is writing
    assert not (listed.writing and (listed.ready or listed.failed))


def test_deleting_an_image_deregisters_it_with_its_snapshots_and_deleting_it_again_succeeds(account, spot):
    """A deregistered AMI's snapshots are still billed unless deleted with it."""
    instance_id = account.add_instance("spot-1", {**REQUIRED_TAGS, **FLEET_LABELS})
    image = spot.snapshot_server(instance_id, SNAPSHOT_DESCRIPTION, SNAPSHOT_LABELS)

    spot.delete_image(image.id)
    spot.delete_image(image.id)

    calls = account.made("DeregisterImage")
    assert [(c["ImageId"], c["DeleteAssociatedSnapshots"]) for c in calls] == [(image.id, True), (image.id, True)]
    assert account.snapshots == {}
    assert spot.list_images(f"{FLEET_LABEL}=snapshot") == []


def test_a_snapshot_the_deregister_left_behind_is_a_provider_error_naming_it(account, spot):
    instance_id = account.add_instance("spot-1", {**REQUIRED_TAGS, **FLEET_LABELS})
    image = spot.snapshot_server(instance_id, SNAPSHOT_DESCRIPTION, SNAPSHOT_LABELS)
    [snapshot_id] = account.snapshots
    account.snapshot_delete_codes[snapshot_id] = "internal-error"

    with pytest.raises(ProviderError, match=snapshot_id):
        spot.delete_image(image.id)


def test_deleting_an_image_outside_the_fleet_is_a_provider_error(account, spot):
    account.images.append(
        {
            "ImageId": "ami-0123456789abcdef0",
            "Name": "someone-elses",
            "OwnerId": ACCOUNT,
            "RootDeviceName": "/dev/sda1",
            "CreationDate": "2026-11-20T00:00:00.000Z",
            "State": "available",
            "Tags": [],
        }
    )
    with pytest.raises(ProviderError, match="UnauthorizedOperation"):
        spot.delete_image("ami-0123456789abcdef0")


@pytest.mark.parametrize("image_id", ["9001", "", "snap-0123456789abcdef0"])
def test_an_image_id_that_is_not_an_ami_id_is_a_provider_error(account, spot, image_id):
    with pytest.raises(ProviderError):
        spot.delete_image(image_id)
    assert account.calls == []


def test_two_images_of_one_description_get_names_that_do_not_clash(account, spot):
    """EC2 refuses a second AMI of a name already in use (FakeAWS answers
    InvalidAMIName.Duplicate), and every bake of a pool describes its image
    as the pool's `image` (cassini-9rx5.39). The name carries the moment it
    was taken and the instance it was taken of; the description is the
    pool's own, which a server's image resolves by."""
    first = account.add_instance("bake-spot-1", {**REQUIRED_TAGS, FLEET_LABEL: "builder"})
    second = account.add_instance("bake-spot-2", {**REQUIRED_TAGS, FLEET_LABEL: "builder"})

    one = spot.snapshot_server(first, "cassini-box", {FLEET_LABEL: "image"})
    two = spot.snapshot_server(second, "cassini-box", {FLEET_LABEL: "image"})

    names = [p["Name"] for p in account.made("CreateImage")]
    assert len(set(names)) == 2
    assert all(name.startswith("cassini-box ") for name in names)
    assert first in names[0] and second in names[1]
    assert re.search(r"\d{8}T\d{6}Z", names[0])
    assert [p["Description"] for p in account.made("CreateImage")] == ["cassini-box", "cassini-box"]
    assert [p["NoReboot"] for p in account.made("CreateImage")] == [True, True]
    assert one.id != two.id


def test_a_description_too_long_for_a_name_keeps_what_makes_the_name_unique(account, spot):
    """CreateImageRequest.Name is 3-128 characters: a long description is
    cut, never the stamp and instance id after it."""
    instance_id = account.add_instance("spot-1", {**REQUIRED_TAGS, **FLEET_LABELS})

    spot.snapshot_server(instance_id, "d" * 200, SNAPSHOT_LABELS)

    [params] = account.made("CreateImage")
    assert len(params["Name"]) == 128 and params["Name"].endswith(instance_id)
    assert params["Description"] == "d" * 200


# --- builders (cassini-9rx5.39) ------------------------------------------------------------


def test_a_builder_launches_on_demand_from_a_template_that_stops_on_shutdown(account, spot):
    """The bake's builder powers itself off once its cloud-init sealed it,
    and the image is taken of its stopped disk. On the servers' template
    that power-off terminates the instance and its root volume with it, so a
    builder launches from a template identical but for
    InstanceInitiatedShutdownBehavior `stop` (ec2 model ShutdownBehavior
    `stop | terminate`), named by its own data hash. On-demand whatever the
    pool's market: the builder must stop and come back as an image, not be
    taken back as spot capacity."""
    builder = spot.create_builder(_request(name="bake-spot-1", labels={FLEET_LABEL: "builder", POOL_LABEL: "spot"}))

    [template] = account.launch_templates
    [group] = account.security_groups
    assert template["Data"] == {
        "SecurityGroupIds": [group["GroupId"]],
        "IamInstanceProfile": {"Name": SERVER_PROFILE},
        "InstanceInitiatedShutdownBehavior": "stop",
        "MetadataOptions": {
            "HttpTokens": "required",
            "HttpEndpoint": "enabled",
            "HttpPutResponseHopLimit": 1,
            "InstanceMetadataTags": "enabled",
        },
    }
    params = _fleet_request(account)
    assert params["TargetCapacitySpecification"] == {"TotalTargetCapacity": 1, "DefaultTargetCapacityType": "on-demand"}
    assert params["OnDemandOptions"] == {"AllocationStrategy": "prioritized"}
    assert "SpotOptions" not in params
    assert account.lifecycle[builder.id] == "on-demand"
    assert account.shutdown_behavior[builder.id] == "stop"
    assert account.instance_tags(builder.id) == {
        **REQUIRED_TAGS,
        "Name": "bake-spot-1",
        FLEET_LABEL: "builder",
        POOL_LABEL: "spot",
    }


def test_servers_keep_the_template_that_terminates_on_shutdown_beside_the_builders(account, spot):
    """Two templates, each named by its own data: a server launched after a
    builder still terminates on its idle guard's power-off (cassini-9rx5.29)."""
    builder = spot.create_builder(_request(name="bake-spot-1", labels={FLEET_LABEL: "builder"}))
    server = spot.create_server(_request(name="burst-2"))

    behaviors = {
        t["LaunchTemplateName"]: t["Data"]["InstanceInitiatedShutdownBehavior"] for t in account.launch_templates
    }
    assert sorted(behaviors.values()) == ["stop", "terminate"]
    assert all(name.startswith("cassini-fleet-") for name in behaviors)
    assert (account.shutdown_behavior[builder.id], account.shutdown_behavior[server.id]) == ("stop", "terminate")
    assert account.lifecycle[server.id] == "spot"


def test_a_builder_is_asked_for_with_its_cloud_init_compressed(account, spot):
    user_data = "#cloud-config\nhostname: bake-spot-1\n" + "# filler\n" * 2000
    builder = spot.create_builder(_request(name="bake-spot-1", labels={FLEET_LABEL: "builder"}, user_data=user_data))
    assert account.user_data[builder.id] == user_data


# --- transport and configuration ------------------------------------------------------


def test_an_unreachable_api_is_a_provider_error(account, spot):
    account.unreachable = True

    with pytest.raises(ProviderError):
        spot.list_servers(EPHEMERAL_SELECTOR)


def test_a_fleet_call_whose_answer_is_lost_says_the_server_may_exist(account, spot, monkeypatch):
    """Everything answers until CreateFleet, whose answer never arrives: EC2
    may have launched the server, so the caller is told to list first."""

    def lost(params: dict[str, Any]) -> dict[str, Any]:
        raise EndpointConnectionError(endpoint_url=f"https://ec2.{REGION}.amazonaws.com/")

    monkeypatch.setattr(account, "_CreateFleet", lost)

    with pytest.raises(ProviderError, match="may exist"):
        spot.create_server(_request())


def test_an_unknown_market_is_refused(account):
    with pytest.raises(ValueError, match="market"):
        _provider(account, market="reserved")


def test_connect_reads_the_named_profile_in_eu_central_1(tmp_path, monkeypatch, account):
    """Credentials come from the AWS profile the pool names; the region is
    the one the IAM policy allows. The profile's keys are fakes in a file the
    test writes."""
    from cassini.fleet import aws

    (tmp_path / "config").write_text("[profile cassini-fleet]\nregion = us-east-1\n")
    (tmp_path / "credentials").write_text(
        "[cassini-fleet]\naws_access_key_id = AKIAPROFILEKEY\naws_secret_access_key = testing\n"
    )
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))

    provider = aws.connect("cassini-fleet", market="spot")

    assert provider.ec2.meta.region_name == REGION
    assert provider.ssm.meta.region_name == REGION
    account.attach(provider.ec2)
    account.add_instance("burst-1", {**REQUIRED_TAGS, **FLEET_LABELS})
    assert [s.name for s in provider.list_servers(EPHEMERAL_SELECTOR)] == ["burst-1"]


def test_connect_with_a_profile_that_does_not_exist_names_it(tmp_path, monkeypatch):
    from cassini.fleet import aws

    with pytest.raises(ProviderError, match="cassini-fleet"):
        aws.connect("cassini-fleet", market="spot")


# --- the fleet service, through the adapter (cassini-9rx5.18) ------------------------------

AWS_POOL_CONFIG = """
[[pool]]
name = "ondemand"
provider = "aws"
profile = "cassini-fleet"
market = "on-demand"
max_servers = 2
runs_per_server = 1
server_types = ["m7a.12xlarge"]
locations = ["eu-central-1a"]
image = "cassini-box"
root_volume_gb = 800
archive_root = "/srv/fleet-archive"
"""


def test_an_aws_pool_lists_through_the_adapter_built_from_its_profile_and_market(tmp_path, monkeypatch, account):
    """With no fake world named, an aws [[pool]] is served by aws.connect()
    with the pool's profile, market, and root volume, and only the knobs the
    pool sets: an unset region is the adapter's own. Its servers come from
    EC2, sized one run per server, and another pool's do not appear."""
    from cassini.fleet import aws, service
    from cassini.fleet.fake import FakeProbe

    (tmp_path / "config").write_text("[profile cassini-fleet]\nregion = us-east-1\n")
    (tmp_path / "credentials").write_text(
        "[cassini-fleet]\naws_access_key_id = AKIAPROFILEKEY\naws_secret_access_key = testing\n"
    )
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    real_connect = aws.connect
    calls: list[tuple[str, dict[str, Any]]] = []

    def connect(profile: str, **options: Any) -> Any:
        calls.append((profile, options))
        provider = real_connect(profile, **options)
        account.attach(provider.ec2)
        account.attach(provider.ssm)
        return provider

    monkeypatch.setattr(aws, "connect", connect)
    cfg = tmp_path / "fleet.toml"
    cfg.write_text(AWS_POOL_CONFIG)
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))
    monkeypatch.delenv("CASSINI_FLEET_FAKE", raising=False)
    account.add_instance("ondemand-1", {**REQUIRED_TAGS, FLEET_LABEL: "ephemeral", POOL_LABEL: "ondemand"})
    account.add_instance("spot-9", {**REQUIRED_TAGS, FLEET_LABEL: "ephemeral", POOL_LABEL: "spot"})
    probe_world = tmp_path / "probe-world.json"
    probe_world.write_text('{"machines": {}}')

    status = service.status(probe=FakeProbe(probe_world))

    assert calls == [("cassini-fleet", {"market": "on-demand", "root_volume_gb": 800})]
    assert status.pool_errors == {}
    [view] = status.machines
    assert (view.machine.name, view.machine.ssh_alias, view.machine.max_runs, view.machine.pool) == (
        "ondemand-1",
        "fleet-ondemand-1",
        1,
        "ondemand",
    )


def test_an_aws_pool_whose_profile_does_not_exist_is_its_pools_error(tmp_path, monkeypatch):
    from cassini.fleet import service
    from cassini.fleet.fake import FakeProbe

    cfg = tmp_path / "fleet.toml"
    cfg.write_text('[[machine]]\nname = "worker-a-vm"\nmax_runs = 3\n' + AWS_POOL_CONFIG)
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))
    monkeypatch.delenv("CASSINI_FLEET_FAKE", raising=False)
    probe_world = tmp_path / "probe-world.json"
    probe_world.write_text('{"machines": {}}')

    status = service.status(probe=FakeProbe(probe_world))

    assert [view.machine.name for view in status.machines] == ["worker-a-vm"]
    assert "cassini-fleet" in status.pool_errors["ondemand"]


# --- live, read-only ----------------------------------------------------------------------


@pytest.mark.network
@pytest.mark.skipif(
    not (os.environ.get("AWS_PROFILE") == "cassini-fleet" and os.environ.get("CASSINI_FLEET_LIVE") == "1"),
    reason="live AWS test: set AWS_PROFILE=cassini-fleet and CASSINI_FLEET_LIVE=1",
)
def test_live_listing_reads_ec2_and_changes_nothing():
    """One read against the real account: the fleet's own selector, nothing
    written. Every server it returns carries the fleet label."""
    from cassini.fleet import aws

    servers = aws.connect(os.environ["AWS_PROFILE"], market="spot").list_servers(EPHEMERAL_SELECTOR)
    for server in servers:
        assert server.labels.get(FLEET_LABEL) == "ephemeral"
        assert server.id.startswith("i-") and server.created_at.tzinfo is not None
