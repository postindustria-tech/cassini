"""`cassini fleet bake` on an AWS pool, through the real EC2 adapter (cassini-9rx5.39).

The bake mirrors the Hetzner one (tests/test_fleet_bake.py): a builder boots
the fleet's cloud-init plus the bake's steps, seals itself, checks the seal,
and powers itself off; the bake images it once it is off and deletes it on
every exit path. On EC2 the builder launches on-demand from a launch
template that stops on shutdown, so the power-off leaves a stopped instance
to image; the servers' template still terminates on shutdown. EC2 says why
an instance stopped, and only a stop by its own operating system
(`Client.InstanceInitiatedShutdown`) is imaged.

Every test drives the CLI, or `bake.bake()` where a clock has to be
injected, with the pool's provider built by context.build() as a
live command builds it: aws.connect() from the pool's profile, its clients
answered by tests/test_fleet_aws.py's FakeAWS at botocore's `before-call`
hook, so every request is validated against the botocore 1.44.9 EC2 model.
FakeAWS runs a guest model: each instance it launched moves one step per
listing, and its own power-off stops or terminates it as its launch
template says.

    which builder?                           on-demand, from the stop-on-shutdown template
    what is imaged, and when?                the stopped builder, once its own OS stopped it
    what does the image carry?               Project, Owner, the fleet's labels, the salesagent commit
                                             and inputs it was built from (cassini-9rx5.41); a name
    an image EC2 gives up on?                the bake ends at once; deregistered, builder terminated
    and the builder?                         terminated once the image is available
    the bake's steps fail?                   the builder stays up; terminated at the deadline, no image
    the builder stopped by anything else?    terminated, no image
    a second bake?                           a new name, and the pool boots the newest image
    the builder's user data?                 gzip-compressed, under 16 KiB, the rendered cloud-config
    a fixed image as the pool's image?       refused before anything is created
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import pathlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from cassini import main, srccache
from cassini.fleet import aws, bake, config, reconcile, transitions
from cassini.fleet import context as context_mod
from cassini.fleet import source as source_mod
from cassini.fleet.journal import JsonlJournal
from tests import fleet_cassini, fleet_keys, fleet_salesagent
from tests.fleet_world import code
from tests.test_fleet_aws import ACCOUNT, REQUIRED_TAGS, UBUNTU_AMI, UBUNTU_SSM, FakeAWS, _request, _tag_map, _tags
from tests.test_fleet_bake import INPUTS, SRC, SUPER

# Spot, so the builder's on-demand launch is a choice the bake makes.
POOL = """
[[pool]]
name = "spot"
provider = "aws"
profile = "cassini-fleet"
market = "spot"
max_servers = 2
runs_per_server = 1
server_types = ["m7a.12xlarge"]
locations = ["eu-central-1a"]
image = "{image}"
tailscale_authkey_file = "{keys}/authkey"
identity_file = "{keys}/fleet-key"
archive_root = "{keys}/archive"
"""

# The guest's steps, one per listing: it boots, runs its cloud-init, seals
# itself, and powers itself off.
SEALS_AND_POWERS_OFF = ["running", "running", "poweroff"]
# Its bake step failed: the power-off waits on a marker never written.
STEPS_FAIL = ["running"]
INSTANCE_INITIATED = "Client.InstanceInitiatedShutdown"


@pytest.fixture(autouse=True)
def _no_aws_configuration_of_the_developer(tmp_path, monkeypatch):
    """As in tests/test_fleet_aws.py: no ~/.aws, no AWS_* of the developer;
    the profile's keys are fakes in files the test writes."""
    for var in [v for v in os.environ if v.startswith("AWS_")]:
        monkeypatch.delenv(var)
    (tmp_path / "aws-config").write_text("[profile cassini-fleet]\nregion = eu-central-1\n")
    (tmp_path / "aws-credentials").write_text(
        "[cassini-fleet]\naws_access_key_id = AKIAPROFILEKEY\naws_secret_access_key = testing\n"
    )
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "aws-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "aws-credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


class Account:
    """A fleet configuration with one AWS pool, and EC2 answered by FakeAWS."""

    def __init__(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp_path
        self.keys = fleet_keys.write_placeholders(tmp_path)
        self.ec2 = FakeAWS()
        self.ec2.images_get_written = True
        self.providers: list[Any] = []
        real_connect = aws.connect

        def connect(profile: str, **options: Any) -> Any:
            provider = real_connect(profile, **options)
            self.ec2.attach(provider.ec2)
            self.ec2.attach(provider.ssm)
            self.providers.append(provider)
            return provider

        monkeypatch.setattr(aws, "connect", connect)
        # These tests exercise the real EC2 adapter, not the builder's ssh
        # transport; test_fleet_supervisor_bake.py covers that separately.
        monkeypatch.setattr(source_mod.SshSupervisorBuild, "build", lambda *_args, **_kwargs: None)
        monkeypatch.delenv("CASSINI_FLEET_FAKE", raising=False)
        self.journal = JsonlJournal(tmp_path / "fleet-journal.jsonl")
        monkeypatch.setenv("CASSINI_FLEET_JOURNAL", str(self.journal.path))
        self.config = tmp_path / "fleet.toml"
        monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(self.config))
        # FakeAWS advances one step per listing, so the polls need no pause.
        monkeypatch.setattr(bake, "_POLL_S", 0.0)
        # The repository salesagent's profile names, as a local stand-in
        # (cassini-2i57.17): what every CLI bake here resolves its source from.
        self.salesagent = fleet_salesagent.serve(tmp_path / "remote", monkeypatch)
        # cassini's own repository, as a local stand-in (cassini-2i57.19):
        # what every CLI bake here resolves its supervisor source from.
        self.cassini = fleet_cassini.Cassini(tmp_path / "remote")
        monkeypatch.setattr(srccache, "REMOTE_URL", str(self.cassini.path))
        self.configure()

    def configure(self, image: str = "cassini-box") -> Account:
        self.config.write_text(POOL.format(image=image, keys=self.keys))
        return self

    def cli(self, *args: str):
        return CliRunner().invoke(main.app, ["fleet", "bake", "--pool", "spot", *args])

    def json(self, *args: str) -> dict:
        result = self.cli(*args, "--json")
        assert result.exception is None or isinstance(result.exception, SystemExit), result.output
        return json.loads(result.stdout)

    def builders(self) -> list[str]:
        """Every instance the account launched with the builder label."""
        return [
            i
            for i, instance in self.ec2.instances.items()
            if _tag_map(instance["Tags"]).get("cassini.fleet") == "builder"
        ]

    def state(self, instance_id: str) -> str:
        return self.ec2.instances[instance_id]["State"]["Name"]

    def baked(self) -> list[dict[str, Any]]:
        return [i for i in self.ec2.images if i["ImageId"] != UBUNTU_AMI]


@pytest.fixture
def account(tmp_path, monkeypatch) -> Account:
    return Account(tmp_path, monkeypatch)


def _fast(**kwargs: Any) -> tuple[bake.Baked, int]:
    """bake.bake() with a clock that advances a minute per sleep, so the
    deadline path runs in microseconds whatever the poll interval; and how
    many minutes it slept."""
    slept = [0]

    def sleep(seconds: float) -> None:
        slept[0] += 1

    kwargs.setdefault("source", SRC)
    kwargs.setdefault("supervisor", SUPER)
    done = bake.bake(clock=lambda: 60.0 * slept[0], sleep=sleep, **kwargs)
    return done, slept[0]


# --- an applied bake ---------------------------------------------------------------


def test_a_bake_images_the_on_demand_builder_its_own_os_stopped_and_then_terminates_it(account):
    account.ec2.guest = SEALS_AND_POWERS_OFF

    payload = account.json("--apply")

    assert payload["error"] is None and payload["leftovers"] == [], payload
    [builder] = account.builders()
    # On-demand, though the pool buys spot, from the template that stops.
    assert account.ec2.lifecycle[builder] == "on-demand"
    assert account.ec2.shutdown_behavior[builder] == "stop"
    # Imaged once its own operating system had stopped it.
    assert account.ec2.imaged_in_state[builder] == ("stopped", INSTANCE_INITIATED)
    [image] = account.baked()
    assert payload["baked_image"]["id"] == image["ImageId"] and payload["baked_image"]["ready"] is True
    # Terminated only once the image was available.
    assert account.ec2.images_at_terminate[builder] == ["available"]
    assert account.state(builder) == "terminated"
    assert code(payload["builder"]) == "done"
    calls = [name for name, _ in account.ec2.calls]
    assert calls.index("CreateImage") < calls.index("TerminateInstances")


def test_aws_bake_tolerates_the_new_builder_missing_from_its_first_listing(account, monkeypatch):
    account.ec2.guest = SEALS_AND_POWERS_OFF
    describe = account.ec2._DescribeInstances
    first_listing = True

    def list_instances(params):
        nonlocal first_listing
        is_builder_listing = any(
            item.get("Name") == "tag:cassini.fleet" and item.get("Values") == ["builder"]
            for item in params.get("Filters", ())
        )
        if first_listing and is_builder_listing and account.builders():
            first_listing = False
            return {"Reservations": []}
        return describe(params)

    monkeypatch.setattr(account.ec2, "_DescribeInstances", list_instances)
    payload = account.json("--apply")
    assert not first_listing
    assert payload["error"] is None and payload["baked_image"]["ready"], payload


@pytest.mark.parametrize("confirmed", [True, False])
def test_aws_bake_failure_prices_only_verified_termination(account, monkeypatch, confirmed):
    start = datetime(2026, 12, 6, 4, 0, tzinfo=timezone.utc)
    ended = start + timedelta(minutes=52, seconds=7)
    original_create = account.ec2._CreateFleet
    original_terminate = account.ec2._TerminateInstances
    terminate_requested = False
    polls = []

    def create(params):
        answer = original_create(params)
        [builder] = account.builders()
        account.ec2.instances[builder].update(LaunchTime=start, PlatformDetails="Linux/UNIX")
        return answer

    def terminate(params):
        nonlocal terminate_requested
        answer = original_terminate(params)
        [builder] = params["InstanceIds"]
        terminating = {"Code": 32, "Name": "shutting-down"}
        account.ec2.instances[builder]["State"] = terminating
        answer["TerminatingInstances"][0]["CurrentState"] = terminating
        terminate_requested = True
        return answer

    def sleep(delay):
        if not terminate_requested:
            return
        polls.append(delay)
        if confirmed and sum(polls) >= 7:
            [builder] = account.builders()
            account.ec2.instances[builder].update(
                State={"Code": 48, "Name": "terminated"},
                StateReason={"Code": "Client.UserInitiatedShutdown"},
                StateTransitionReason=f"User initiated ({ended:%Y-%m-%d %H:%M:%S} GMT)",
            )

    monkeypatch.setattr(account.ec2, "_CreateFleet", create)
    monkeypatch.setattr(account.ec2, "_TerminateInstances", terminate)
    monkeypatch.setattr(source_mod.SshSupervisorBuild, "build", lambda *_a, **_kw: "builder SSH failed")
    monkeypatch.setattr(aws, "time", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(aws.AwsProvider, "_catalogue_rate", lambda *_a, **_kw: (Decimal("3.60"), "catalogue fixture"))
    result = account.cli("--apply")
    assert result.exit_code == 1 and "builder SSH failed" in result.output, result.output
    history = transitions.billing_history(account.journal.history())
    [resource] = history.resources
    assert resource.started_at == start
    assert resource.ended_at == (ended if confirmed else None)
    assert sum(polls) == (7 if confirmed else 12)
    assert not history.issues
    if confirmed:
        assert resource.end_basis == "provider-termination"
    else:
        assert resource.end_basis == "observed-gone"

    # Applying reconcile uses the SDK fixture's catalogue response, with
    # no production credentials or network. A repeated reconcile preserves
    # the computed charge date, period, and amount.
    for _ in range(2):
        reconcile.reconcile(apply=True, providers=lambda _: account.providers[-1])
    settled = transitions.billing_history(account.journal.history())
    compute = [charge for charge in settled.charges if charge.component == "compute"]
    if confirmed:
        [charge] = compute
        assert (charge.amount, charge.started_at, charge.ended_at) == (Decimal("3.127"), start, ended)
    else:
        assert not compute
    assert not settled.issues


def test_the_image_is_tagged_for_the_policy_and_the_fleet_and_described_as_the_pools_image(account):
    account.ec2.guest = SEALS_AND_POWERS_OFF

    payload = account.json("--apply")

    assert payload["error"] is None, payload
    [params] = account.ec2.made("CreateImage")
    tagged = {spec["ResourceType"]: _tag_map(spec["Tags"]) for spec in params["TagSpecifications"]}
    assert set(tagged) == {"image", "snapshot"}
    for tags in tagged.values():
        assert {k: tags[k] for k in REQUIRED_TAGS} == REQUIRED_TAGS
        assert (tags["cassini.fleet"], tags["cassini.pool"]) == ("image", "spot")
        assert tags["cassini.created-at"] == payload["image_labels"]["cassini.created-at"]
    assert params["Description"] == "cassini-box"
    assert params["Name"].startswith("cassini-box ") and params["Name"] != "cassini-box"


def test_the_builder_boots_ubuntu_24_04_from_its_ssm_parameter_labelled_as_a_builder(account):
    account.ec2.guest = SEALS_AND_POWERS_OFF

    payload = account.json("--apply")

    assert payload["builder"]["base_image"] == UBUNTU_SSM
    assert [p["Name"] for p in account.ec2.made("GetParameter")] == [UBUNTU_SSM]
    [fleet] = account.ec2.made("CreateFleet")
    [config] = fleet["LaunchTemplateConfigs"]
    assert {o["ImageId"] for o in config["Overrides"]} == {UBUNTU_AMI}
    [builder] = account.builders()
    tags = account.ec2.instance_tags(builder)
    assert tags["cassini.fleet"] == "builder" and tags["cassini.pool"] == "spot"
    assert tags["Name"].startswith("bake-spot-")


def test_every_user_data_the_bake_sends_is_gzip_under_16k_and_the_rendered_cloud_config(account):
    """The builder's cloud-init, the fleet's own plus the bake's steps, is
    the largest user data cassini sends: EC2's 16 KiB limit counts what it
    receives, and the adapter sends it gzip-compressed, which cloud-init
    decompresses (cloud-init 24.4 user_data.py:381). FakeAWS fails any
    launch whose user data is not gzip or is over 16 KiB as received
    (test_fleet_aws.py `_sent_user_data`), so a bake that ends without an
    error sent it under the limit. The room under the limit is
    test_fleet_cloud_init.py's."""
    account.ec2.guest = SEALS_AND_POWERS_OFF

    payload = account.json("--apply")

    assert payload["error"] is None, payload
    [builder] = account.builders()
    [fleet] = account.ec2.made("CreateFleet")
    sent = base64.b64decode(
        fleet["LaunchTemplateConfigs"][0]["LaunchTemplateSpecification"]["LaunchTemplateSpecificationUserData"]
    )
    assert sent[:2] == b"\x1f\x8b"
    text = gzip.decompress(sent).decode()
    assert text == account.ec2.user_data[builder]
    assert text.startswith("#cloud-config\n")
    cfg = config.load()
    assert cfg is not None
    [pool] = cfg.pools
    resolved = fleet_salesagent.source(payload["salesagent"]["commit"], payload["salesagent"]["inputs"])
    supervisor = bake.resolve_supervisor(context_mod.build())
    assert text == bake.builder_user_data(pool, payload["builder"]["name"], resolved, supervisor)
    # The raw text is the large one: compression is what brings it under.
    assert len(text.encode()) > 2 * len(sent)
    assert "touch /run/cassini-fleet-bake-ok" in text and "cloud-init clean --logs" in text
    assert fleet_keys.AUTHKEY in text


# --- the builder is terminated, and nothing imaged, on every failure ---------------------


def test_a_builder_whose_steps_fail_stays_up_until_the_deadline_then_is_terminated_with_no_image(account):
    """A failing bake step never powers the builder off: the power-off waits
    on the marker the step writes last, after its seal checked itself. The
    builder keeps running; the bake terminates it at its deadline and
    images nothing."""
    account.ec2.guest = STEPS_FAIL

    done, minutes = _fast(apply=True, pool_name="spot", timeout_s=600)

    assert done.error is not None and "did not power itself off" in done.error
    [builder] = account.builders()
    assert account.ec2.made("CreateImage") == []
    assert account.baked() == []
    assert account.state(builder) == "terminated"
    assert done.builder_deleted
    # It waited out its deadline: ten minutes at a minute a poll.
    assert minutes >= 10


@pytest.mark.parametrize(
    "reason",
    ["Client.UserInitiatedShutdown", "Server.ScheduledStop", "Server.InternalError", ""],
    ids=["by-the-api", "scheduled", "internal-error", "no-reason"],
)
def test_a_builder_stopped_by_anything_but_its_own_os_is_terminated_and_nothing_is_imaged(account, reason):
    """Its disk is not known to be sealed: whatever stopped it, it was not
    the power-off the seal gates. The bake ends at once, without waiting
    out its deadline."""
    account.ec2.guest = ["running", "running", f"api-stop:{reason}"]

    done, minutes = _fast(apply=True, pool_name="spot", timeout_s=600)

    assert done.error is not None and "own operating system" in done.error
    [builder] = account.builders()
    assert account.ec2.made("CreateImage") == []
    assert account.state(builder) == "terminated"
    assert done.builder_deleted
    assert minutes < 10


def test_a_builder_stopped_by_anything_but_its_own_os_fails_the_command(account):
    account.ec2.guest = ["running", "api-stop:Client.UserInitiatedShutdown"]

    result = account.cli("--apply", "--timeout-minutes", "1")

    assert result.exit_code == 1
    assert "no image baked" in result.output
    assert account.baked() == []


def test_the_ami_and_its_snapshots_carry_the_salesagent_commit_and_inputs(account):
    """cassini-9rx5.41: the image says which salesagent it holds, so the
    hourly rebake can tell whether main's build inputs moved since."""
    account.ec2.guest = SEALS_AND_POWERS_OFF

    payload = account.json("--apply")

    assert payload["error"] is None, payload
    [params] = account.ec2.made("CreateImage")
    for spec in params["TagSpecifications"]:
        tags = _tag_map(spec["Tags"])
        assert tags["cassini.salesagent-commit"] == account.salesagent.head
        assert tags["cassini.salesagent-inputs"] == INPUTS


@pytest.mark.parametrize("state", ["failed", "error", "invalid"])
def test_an_image_ec2_gives_up_on_ends_the_bake_at_once_and_is_deregistered(account, state):
    """It will never be available: the bake stops waiting, deregisters it
    with its snapshots, and terminates the builder."""
    account.ec2.guest = SEALS_AND_POWERS_OFF
    account.ec2.images_end_as = state

    done, minutes = _fast(apply=True, pool_name="spot", timeout_s=3600)

    assert done.error is not None and "gave up" in done.error, done.error
    assert minutes < 10
    assert [i["State"] for i in account.baked()] == ["deregistered"]
    [builder] = account.builders()
    assert account.state(builder) == "terminated" and done.builder_deleted


# --- a second bake, and the server that boots from it ------------------------------------


def test_a_second_bake_names_its_image_anew_and_the_pool_boots_the_newest(account):
    account.ec2.guest = SEALS_AND_POWERS_OFF

    first = account.json("--apply")
    second = account.json("--apply")

    assert first["error"] is None and second["error"] is None, (first, second)
    names = [p["Name"] for p in account.ec2.made("CreateImage")]
    assert len(names) == len(set(names)) == 2
    assert {i["ImageId"] for i in account.baked()} == {first["baked_image"]["id"], second["baked_image"]["id"]}
    account.ec2.guest = None
    [provider] = account.providers[-1:]

    provider.create_server(_request(name="spot-1", image="cassini-box"))

    launched = account.ec2.made("CreateFleet")[-1]
    [config] = launched["LaunchTemplateConfigs"]
    assert {o["ImageId"] for o in config["Overrides"]} == {second["baked_image"]["id"]}
    # From the servers' template, which terminates on shutdown.
    server = launched["TagSpecifications"]
    assert any(_tag_map(s["Tags"]).get("Name") == "spot-1" for s in server)
    [spot_1] = [i for i, inst in account.ec2.instances.items() if _tag_map(inst["Tags"]).get("Name") == "spot-1"]
    assert account.ec2.shutdown_behavior[spot_1] == "terminate"
    assert account.ec2.lifecycle[spot_1] == "spot"


# --- refusals ----------------------------------------------------------------------------


@pytest.mark.parametrize("image", ["ami-0123456789abcdef0", UBUNTU_SSM])
def test_a_pool_image_that_names_a_fixed_aws_image_is_refused_before_anything_is_created(account, image):
    """The image takes the pool's `image` as its description, and a server
    of the pool resolves an AMI id or an SSM parameter as that fixed image:
    baking under one would make an image no server boots."""
    account.configure(image=image)
    account.ec2.guest = SEALS_AND_POWERS_OFF

    result = account.cli("--apply")

    assert result.exit_code == 2
    assert "names a fixed image" in result.output and image in result.output
    assert account.ec2.made("CreateFleet") == [] and account.ec2.made("CreateImage") == []


def test_a_dry_run_names_the_aws_base_image_and_creates_nothing(account):
    payload = account.json()

    assert payload["applied"] is False and payload["error"] is None
    assert payload["builder"]["base_image"] == UBUNTU_SSM
    assert payload["builder"]["labels"]["cassini.fleet"] == "builder"
    assert [name for name, _ in account.ec2.calls if not name.startswith("Describe")] == []


def test_the_builders_deadline_is_labelled_on_it(account):
    """created + 2 x --timeout-minutes, so the sweep knows when no live bake
    can still own it (cassini-9rx5.33, moved here)."""
    account.ec2.guest = SEALS_AND_POWERS_OFF

    payload = account.json("--apply", "--timeout-minutes", "30")

    labels = payload["builder"]["labels"]
    assert int(labels["cassini.deadline"]) == int(labels["cassini.created-at"]) + 2 * 30 * 60 + 10 * 60
    [builder] = account.builders()
    assert account.ec2.instance_tags(builder)["cassini.deadline"] == labels["cassini.deadline"]
    created = datetime.fromtimestamp(int(labels["cassini.created-at"]), timezone.utc)
    assert abs((datetime.now(timezone.utc) - created).total_seconds()) < 120


# --- an AMI the fleet ages out, and one it never does (cassini-2i57.27 review) -----------
#
# Reconcile and the bake delete an image still being written once no bake can
# wait on it: 610 minutes after its creation, twice the 300-minute ceiling of
# --timeout-minutes plus ten. Only EC2's `pending` is being written. An AMI an
# operator disabled, one EC2 holds `transient`, or one in a state this version
# cannot read is kept and reported, however old: before this, each read as
# being written, and the next reconcile deregistered it with its snapshots.

PAST_ANY_BAKE = timedelta(hours=11)
# Not being written, and kept whatever its age.
NOT_WRITTEN = ["disabled", "transient", "frozen"]


def _ami(account: Account, image_id: str, state: str, created: datetime) -> str:
    """A fleet image of the spot pool in `state`, as EC2 lists it."""
    account.ec2.images.append(
        {
            "ImageId": image_id,
            "Name": f"cassini-box {image_id}",
            "Description": "cassini-box",
            "OwnerId": ACCOUNT,
            "RootDeviceName": "/dev/sda1",
            "CreationDate": created.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "State": state,
            "Tags": _tags({**REQUIRED_TAGS, "cassini.fleet": "image", "cassini.pool": "spot"}),
        }
    )
    return image_id


def _reconcile(account: Account, monkeypatch: pytest.MonkeyPatch, *args: str):
    monkeypatch.setenv("CASSINI_FLEET_SSH_CONFIG", str(account.tmp / "ssh" / "cassini-fleet.conf"))
    return CliRunner().invoke(main.app, ["fleet", "reconcile", *args])


def _deregistered(account: Account) -> list[str]:
    return [params["ImageId"] for params in account.ec2.made("DeregisterImage")]


@pytest.mark.parametrize("state", NOT_WRITTEN)
def test_reconcile_deregisters_only_an_ami_still_pending_past_any_bake(account, monkeypatch, state):
    account.ec2.images_get_written = False
    now = datetime.now(timezone.utc)
    stuck = _ami(account, "ami-0000000000000a001", "pending", now - PAST_ANY_BAKE)
    other = _ami(account, "ami-0000000000000a002", state, now - 30 * PAST_ANY_BAKE)

    result = _reconcile(account, monkeypatch, "--apply", "--json")

    assert result.exit_code == 1, result.output
    images = {i["id"]: i for i in json.loads(result.stdout)["images"]}
    assert (images[stuck]["state"], images[stuck]["stuck"], code(images[stuck])) == ("creating", True, "done")
    kept = images[other]
    assert (kept["state"], kept["stuck"], kept["verdict"]["action"], code(kept)) == ("unknown", False, "keep", None)
    assert _deregistered(account) == [stuck]
    text = _reconcile(account, monkeypatch)
    assert f"image {other}" in text.stdout.replace("\n", " ") and "kept" in text.stdout


def test_reconcile_keeps_an_ami_ec2_finished_after_the_listing_it_was_judged_on(account, monkeypatch):
    """cassini-2i57.27 review: reconcile retires images after every server's
    copy, minutes to hours after its listing. EC2 answers this AMI pending
    once, then finishes it; read again just before the delete, it is ready,
    so it is kept."""
    account.ec2.images_get_written = True
    image = _ami(account, "ami-0000000000000a003", "pending", datetime.now(timezone.utc) - PAST_ANY_BAKE)

    result = _reconcile(account, monkeypatch, "--apply", "--json")

    assert result.exit_code == 0, result.output
    [judged] = json.loads(result.stdout)["images"]
    assert (judged["id"], code(judged), judged["state"], judged["stuck"]) == (image, "kept", "ready", False)
    assert _deregistered(account) == []
    assert [i["State"] for i in account.ec2.images if i["ImageId"] == image] == ["available"]


@pytest.mark.parametrize("state", NOT_WRITTEN)
def test_the_bakes_prune_names_only_an_ami_still_pending_past_any_bake(account, state):
    account.ec2.images_get_written = False
    now = datetime.now(timezone.utc)
    stuck = _ami(account, "ami-0000000000000a001", "pending", now - PAST_ANY_BAKE)
    _ami(account, "ami-0000000000000a002", state, now - 30 * PAST_ANY_BAKE)

    payload = account.json()

    assert payload["would_prune"] == [stuck]


@pytest.mark.parametrize("state", NOT_WRITTEN)
def test_an_applied_bake_never_prunes_an_ami_in_a_state_that_is_not_being_written(account, state):
    account.ec2.guest = SEALS_AND_POWERS_OFF
    other = _ami(account, "ami-0000000000000a002", state, datetime.now(timezone.utc) - 30 * PAST_ANY_BAKE)

    payload = account.json("--apply")

    assert payload["error"] is None and payload["leftovers"] == [], payload
    assert other not in payload["pruned"]
    assert other not in _deregistered(account)
