"""Where the fleet's two credentials go, and where they must not (cassini-9rx5.27).

Every fleet server's cloud-init carries the pool's Tailscale auth key and,
for a Hetzner pool, the fleet project's API token (its idle guard,
cassini-9rx5.23). Both reach the provider's create and nothing a person or a
test keeps. The fake provider records each create's user_data in the world
file, which a test prints on failure and pytest keeps on disk, so it cuts
both out, and keeps none of the text when either cannot be read to cut out.

Every test drives the real CLI against a `CASSINI_FLEET_FAKE` world
(tests/fleet_world.py's World), with placeholder key files in the test's
own directory.

The questions, and the tests that answer them:

    does the world hold either after `fleet up`?          no, the create still records a user_data
    after `fleet reconcile` on those servers?             no
    after `fleet bake`, whose builder carries both?       no
    and the fake, when a token file cannot be read?       it keeps none of the user_data (a test of the fake)
    does the design say who on a server can read them?    yes, in two sentences: the metadata service, and sudo
"""

from __future__ import annotations

import pathlib

from cassini.fleet import fake
from cassini.fleet.domain import ServerRequest
from tests.fleet_world import WITNESS, WITNESS_READS, World
from tests.test_fleet_bake import BOOTS_AND_POWERS_OFF, KEY

TOKEN = "hcloud-token-placeholder"
DESIGN = pathlib.Path(__file__).resolve().parents[1] / "docs" / "architecture" / "fleet.md"


def _assert_holds_neither(world: World) -> None:
    text = world.path.read_text()
    assert KEY not in text, "the Tailscale auth key reached the fake world file"
    assert TOKEN not in text, "the Hetzner token reached the fake world file"


def test_up_records_the_create_without_the_key_or_the_token(world):
    world.make()

    result = world.cli("up", "--apply")

    assert result.exit_code == 0, result.output
    _assert_holds_neither(world)
    [created] = world.read()["created"]
    assert created["user_data"].startswith("#cloud-config\n")
    assert fake.REDACTED in created["user_data"]
    assert fake.REDACTED_TOKEN in created["user_data"]


def test_reconcile_over_the_servers_up_made_leaves_neither_in_the_world(world):
    # A permanent machine reads beside the new servers, which read nothing
    # yet, so the controller is not suspect and the run exits 0 (cassini-2i57.9).
    world.make(WITNESS + world.pool(), WITNESS_READS)
    assert world.cli("up", "--count", "2", "--apply").exit_code == 0

    result = world.cli("reconcile", "--apply")

    assert result.exit_code == 0, result.output
    _assert_holds_neither(world)


def test_an_applied_bake_leaves_neither_in_the_world(world):
    """The builder boots the fleet's cloud-init plus the bake's tail, so its
    create carries both."""
    world.salesagent()
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)

    payload = world.json("bake", "--apply")

    assert payload["error"] is None and payload["baked_image"] is not None, payload
    _assert_holds_neither(world)
    [created] = world.read()["created"]
    assert created["labels"]["cassini.fleet"] == "builder"
    assert fake.REDACTED_TOKEN in created["user_data"]


def test_the_fake_provider_records_none_of_the_user_data_when_the_token_file_cannot_be_read(world):
    """A test of the fake provider, which is test support, not of anything
    production does: it keeps the world file clean. The fake reads the
    token file again to cut the token out of the copy it records there;
    when it cannot, it cannot know what to cut, so it records none of the
    text."""
    world.make()
    pool = _pool(world)
    (world.tmp / "hcloud-token").unlink()
    provider = fake.FakeProvider(world.path, pool)

    provider.create_server(
        ServerRequest(
            name="burst-1",
            server_types=pool.server_types,
            locations=pool.locations,
            image=pool.image,
            labels={"cassini.fleet": "ephemeral", "cassini.pool": pool.name},
            user_data=f"#cloud-config\nkey: {KEY}\ntoken: {TOKEN}\n",
        )
    )

    _assert_holds_neither(world)
    [created] = world.read()["created"]
    assert "withheld" in created["user_data"]


def _pool(world: World):
    from cassini.fleet import config

    cfg = config.load()
    assert cfg is not None
    [pool] = cfg.pools
    return pool


def test_the_design_says_who_on_a_server_can_read_both():
    """Both credentials are fleet-only by design, because a server cannot
    keep them from anything running on it: its metadata service hands the
    user_data to any process that asks, test containers included, and
    sacirunner's passwordless sudo reads the root-only token file. The two
    sentences of the design's "Metadata block" that say so, word for word;
    the words alone appear elsewhere in it."""
    text = " ".join(DESIGN.read_text().split())
    for sentence in (
        "Both travel in the server's user_data, and the provider's metadata service (169.254.169.254) returns the "
        "user_data to any process on the server that asks.",
        "Nor does the rule keep out sacirunner itself: sacirunner has passwordless sudo, so it can still read the "
        "metadata service and the root-only token file.",
    ):
        assert sentence in text, f"docs/architecture/fleet.md no longer says: {sentence}"
