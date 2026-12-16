"""`cassini fleet bake` reads its source from the profile and decides the rebake itself (cassini-2i57.17).

The bake pre-builds salesagent (cassini-9rx5.41), and what that meant was the
tool's: the repository, the build inputs and the build steps were literals in
fleet/bake.py, the inputs and the repository again in scripts/fleet-cron.sh.
Only the cron script resolved salesagent main and the digest of those inputs,
and only it kept the record of a failed attempt, so `cassini fleet bake
--if-changed` run by hand and the hourly tick could decide two ways on the
same inputs (the review's AR-08, LR-05, DRY-23). Now salesagent's profile
declares them ([tool.cassini.bake] in cassini/profiles/salesagent.toml), and
the command resolves the branch's head, computes the digest, and keeps the
failed attempts; the cron runs it once per pool and decides nothing
(tests/test_fleet_cron_script.py).

Every test drives the real CLI against the fake world, with salesagent a
local repository the profile's URL is routed to (tests/fleet_salesagent.py).

The questions, and the tests that answer them:

    which salesagent?                    the head of the branch the profile names, from its repository
    which files move the inputs?         the ones the profile names and no other; a deleted one too
    the inputs' value?                   the one the cron gave the same tree, so labelled images stay current
    main moves?                          the next bake reads the new head
    salesagent cannot be read?           nothing baked, exit 1
    no profile declares a bake?          refused, exit 2; a malformed one is refused naming the key
    a bake of these inputs failed?       --if-changed holds them for that pool until they change; a bake
                                         without it tries again; a dry run says so and changes nothing
    what is a failed attempt?            one that asked the provider for a builder and got no image; a
                                         refusal, or a failure before the create, holds nothing
    a bake that baked an image?          clears the pool's failed attempts, and no other pool's
    a marker the cron left?              still holds its inputs
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from tests.fleet_salesagent import FIXED_TREE_INPUTS, WITHOUT_DOCKERFILE_TEST, repo_url
from tests.fleet_world import World

# The statuses a newly created builder reports on successive listings: it
# boots, runs its cloud-init, and powers itself off.
BOOTS_AND_POWERS_OFF = ["initializing", "running", "running", "off"]
HOUR = timedelta(hours=1)


def _image(id_: str, created: datetime, inputs: str, pool: str = "burst") -> dict:
    return {
        "id": id_,
        "description": "cassini-box",
        "created_at": created.isoformat(),
        "labels": {
            "cassini.fleet": "image",
            "cassini.pool": pool,
            "cassini.salesagent-commit": "a" * 40,
            "cassini.salesagent-inputs": inputs,
        },
        "ready": True,
    }


def _two_pools(world: World) -> str:
    """Two Hetzner pools, `burst` and `burst-2`: one name the other's
    prefix, as a careless glob over the record's file names would mix."""
    return world.pool().replace("[pool]", "[[pool]]") + world.pool(name="burst-2").replace("[pool]", "[[pool]]")


# --- which salesagent ------------------------------------------------------------


def test_a_bake_pre_builds_the_head_of_the_branch_the_profile_names(world):
    repo = world.salesagent()
    world.make()

    payload = world.json("bake")

    assert payload["error"] is None, payload
    source = payload["salesagent"]
    assert (source["profile"], source["repo"], source["branch"]) == ("salesagent", repo_url(), "main")
    assert source["commit"] == repo.head
    assert source["inputs"] == FIXED_TREE_INPUTS


def test_the_builder_fetches_that_commit_from_the_profiles_repository(world):
    repo = world.salesagent()
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)

    payload = world.json("bake", "--apply")

    assert payload["error"] is None, payload
    [created] = world.created()
    assert f"git fetch -q --depth 1 {repo_url()} {repo.head}" in created["user_data"]
    labels = world.images()[payload["baked_image"]["id"]]["labels"]
    assert labels["cassini.salesagent-commit"] == repo.head
    assert labels["cassini.salesagent-inputs"] == FIXED_TREE_INPUTS


@pytest.mark.parametrize(
    ("path", "moves"),
    [
        ("uv.lock", True),
        ("pyproject.toml", True),
        ("tests/storyboard/runner/package-lock.json", True),
        ("scripts/creative-agent-stack.sh", True),
        ("Dockerfile", True),
        ("Dockerfile.test", True),
        ("README.md", False),
        ("src/core/main.py", False),
    ],
)
def test_the_inputs_move_with_the_files_the_profile_names_and_no_other(world, path, moves):
    """uv.lock, package-lock.json and ADCP_PIN's script (cassini-9rx5.41),
    and the other files the cached layers are keyed on."""
    repo = world.salesagent()
    world.make()
    before = world.json("bake")["salesagent"]
    text = 'ADCP_PIN="0000000000aa"\n' if path.endswith("creative-agent-stack.sh") else "changed\n"
    head = repo.commit(f"change {path}", {path: text})

    after = world.json("bake")["salesagent"]

    assert after["commit"] == head != before["commit"]
    assert (after["inputs"] != before["inputs"]) is moves


def test_a_deleted_input_is_an_input_too(world):
    """A file salesagent deletes is a change, never an error."""
    repo = world.salesagent()
    repo.git("rm", "-q", "Dockerfile.test")
    repo.commit("drop the test image")
    world.make()

    result = world.cli("bake", "--json")

    assert result.exit_code == 0, result.output
    assert world.json("bake")["salesagent"]["inputs"] == WITHOUT_DOCKERFILE_TEST


def test_an_image_the_cron_labelled_before_still_reads_up_to_date(world):
    """The cron's shell computed the inputs of every image baked before
    cassini-2i57.17; the same tree must give the same value, or every pool
    rebakes once for nothing."""
    world.salesagent()
    world.make(
        boot_statuses=BOOTS_AND_POWERS_OFF, images=[_image("901", datetime.now(timezone.utc), FIXED_TREE_INPUTS)]
    )
    before = world.read()

    payload = world.json("bake", "--if-changed", "--apply")

    assert (payload["up_to_date"], payload["skipped"], payload["baked_image"]) == (True, "up-to-date", None)
    assert world.read() == before


def test_the_next_bake_reads_main_where_it_moved(world):
    """The mirror is fetched by every bake, not cloned once."""
    repo = world.salesagent()
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    first = world.json("bake", "--apply")
    head = repo.commit("bump", {"uv.lock": "version = 2\n"})

    second = world.json("bake", "--if-changed", "--apply")

    assert first["salesagent"]["commit"] != head
    assert second["salesagent"]["commit"] == head and second["baked_image"] is not None, second
    assert second["baked_image"]["labels"]["cassini.salesagent-commit"] == head


# --- a source that cannot be had ----------------------------------------------------


def test_a_salesagent_that_cannot_be_read_bakes_nothing_and_exits_1(world):
    """No stand-in: the profile's repository answers nothing."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    before = world.read()

    result = world.cli("bake", "--if-changed", "--apply")

    assert result.exit_code == 1, result.output
    assert "no image baked" in result.output and repo_url() in result.output
    assert world.read() == before


_A_PROFILE = '[tool.cassini]\nname = "other"\ncompose_file = "compose.yml"\nservice = "tests"\n'


def test_a_profile_that_declares_no_bake_is_refused(world):
    world.salesagent()
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    path = world.use_profile(_A_PROFILE)
    before = world.read()

    result = world.cli("bake", "--apply")

    assert result.exit_code == 2, result.output
    assert "[tool.cassini.bake]" in result.output and str(path) in result.output
    assert world.read() == before


_BAKE = (
    '[tool.cassini.bake]\nrepo = "https://example.invalid/other.git"\nbranch = "main"\n'
    'inputs = ["uv.lock"]\nbuild = ["make image"]\n'
)


@pytest.mark.parametrize(
    ("table", "key"),
    [
        (_BAKE.replace('repo = "https://example.invalid/other.git"\n', ""), "repo"),
        (_BAKE.replace('branch = "main"', 'branch = ""'), "branch"),
        (_BAKE.replace('inputs = ["uv.lock"]', 'inputs = "uv.lock"'), "inputs"),
        (_BAKE.replace('inputs = ["uv.lock"]', "inputs = []"), "inputs"),
        (_BAKE.replace('build = ["make image"]', 'build = ["make\\nimage"]'), "build"),
        (_BAKE.replace('build = ["make image"]', "build = []"), "build"),
        (_BAKE + 'steps = ["make image"]\n', "steps"),
    ],
    ids=["no-repo", "empty-branch", "inputs-not-a-list", "no-inputs", "two-line-step", "no-build", "unknown-key"],
)
def test_a_malformed_bake_table_is_refused_naming_the_key(world, table, key):
    world.salesagent()
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    path = world.use_profile(_A_PROFILE + table)
    before = world.read()

    result = world.cli("bake", "--apply")

    assert result.exit_code == 2, result.output
    assert key in result.output and str(path) in result.output
    assert world.read() == before


# --- failed attempts ------------------------------------------------------------------


def test_a_failed_bake_holds_its_inputs_from_if_changed_until_a_bake_without_it(world):
    """A bake that fails costs a builder for up to the bake's whole
    timeout, so --if-changed must not try the same inputs every hour
    (cassini-9rx5.41's review); the weekly bake, without it, still does."""
    world.salesagent()
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, snapshot_fail="image quota exceeded")

    failed = world.cli("bake", "--if-changed", "--apply")
    assert failed.exit_code == 1, failed.output
    assert len(world.created()) == 1

    held = world.cli("bake", "--if-changed", "--apply")
    assert held.exit_code == 0, held.output
    assert "failed at" in held.output and "not retried" in held.output
    assert len(world.created()) == 1
    payload = world.json("bake", "--if-changed", "--apply")
    assert payload["skipped"] == "failed-attempt" and payload["baked_image"] is None
    assert payload["failed_attempt"]["inputs"] == FIXED_TREE_INPUTS
    assert len(world.created()) == 1

    world.update(snapshot_fail=None)
    weekly = world.json("bake", "--apply")
    assert weekly["error"] is None and weekly["baked_image"] is not None, weekly
    assert len(world.created()) == 2
    assert world.json("bake")["failed_attempt"] is None


def test_new_inputs_are_baked_whatever_failed_before(world):
    repo = world.salesagent()
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, snapshot_fail="image quota exceeded")
    assert world.cli("bake", "--if-changed", "--apply").exit_code == 1
    world.update(snapshot_fail=None)
    repo.commit("move the lock", {"uv.lock": "changed\n"})

    payload = world.json("bake", "--if-changed", "--apply")

    assert payload["skipped"] is None and payload["baked_image"] is not None, payload
    assert len(world.created()) == 2


def test_a_dry_run_says_the_inputs_are_held_and_changes_nothing(world):
    world.salesagent()
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, snapshot_fail="image quota exceeded")
    assert world.cli("bake", "--if-changed", "--apply").exit_code == 1
    state = sorted(p.name for p in world.state.rglob("*"))

    dry = world.cli("bake", "--if-changed")

    assert dry.exit_code == 0, dry.output
    assert "not retried" in dry.output
    assert sorted(p.name for p in world.state.rglob("*")) == state


def test_an_uncertain_create_holds_the_inputs(world):
    """It asked for a builder: a create that raised may have gone through
    and billed one, and an hourly retry would buy another."""
    world.salesagent()
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, create_errors={"burst": "request timed out"})
    assert world.cli("bake", "--if-changed", "--apply").exit_code == 1

    payload = world.json("bake", "--if-changed", "--apply")

    assert payload["skipped"] == "failed-attempt"


def test_a_builder_capacity_refusal_leaves_the_inputs_eligible_for_retry(world):
    world.salesagent()
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, no_capacity=["burst"])

    failed = world.cli("bake", "--if-changed", "--apply")

    assert failed.exit_code == 1, failed.output
    assert "capacity" in failed.output
    assert not world.created()
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    payload = world.json("bake", "--if-changed", "--apply")
    assert payload["baked_image"] is not None, payload
    assert payload["failed_attempt"] is None


def test_an_unreadable_attempt_record_reports_the_pool_on_failure(world):
    world.salesagent()
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    (world.state / "cassini" / f"rebake-failed-burst-{FIXED_TREE_INPUTS}").mkdir(parents=True)
    before = world.read()

    result = world.cli("bake", "--if-changed", "--apply")

    assert result.exit_code == 1, result.output
    assert "the record of failed bakes in pool burst could not be read" in result.stderr
    assert world.read() == before


@pytest.mark.parametrize(
    "broken",
    [
        {"list_errors": {"burst": "HTTP 503"}},
        {"config": "fixed-image"},
    ],
    ids=["a-listing-that-failed", "a-refusal"],
)
def test_a_failure_before_any_create_holds_nothing(world, broken):
    """Nothing was bought, and holding the inputs until the weekly bake
    would leave the pool on its old image for a week."""
    world.salesagent()
    if "config" in broken:
        world.make(world.pool(image="ubuntu-24.04"), boot_statuses=BOOTS_AND_POWERS_OFF)
    else:
        world.make(boot_statuses=BOOTS_AND_POWERS_OFF, **broken)
    assert world.cli("bake", "--if-changed", "--apply").exit_code in (1, 2)
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)

    payload = world.json("bake", "--if-changed", "--apply")

    assert payload["failed_attempt"] is None and payload["skipped"] is None
    assert payload["baked_image"] is not None, payload


def test_an_image_baked_in_one_pool_clears_only_that_pools_failed_attempts(world):
    world.salesagent()
    world.make(_two_pools(world), boot_statuses=BOOTS_AND_POWERS_OFF, snapshot_fail="image quota exceeded")
    for pool in ("burst", "burst-2"):
        assert world.cli("bake", "--pool", pool, "--if-changed", "--apply").exit_code == 1
    world.update(snapshot_fail=None)

    baked = world.json("bake", "--pool", "burst", "--apply")

    assert baked["baked_image"] is not None, baked
    assert world.json("bake", "--pool", "burst")["failed_attempt"] is None
    assert world.json("bake", "--pool", "burst-2", "--if-changed", "--apply")["skipped"] == "failed-attempt"


def test_a_failed_attempt_holds_only_its_own_pool(world):
    world.salesagent()
    world.make(_two_pools(world), boot_statuses=BOOTS_AND_POWERS_OFF, snapshot_fail="image quota exceeded")
    assert world.cli("bake", "--pool", "burst-2", "--if-changed", "--apply").exit_code == 1
    world.update(snapshot_fail=None)

    payload = world.json("bake", "--pool", "burst", "--if-changed", "--apply")

    assert payload["skipped"] is None and payload["baked_image"] is not None, payload


def test_a_marker_the_cron_left_still_holds_its_inputs(world):
    """scripts/fleet-cron.sh wrote rebake-failed-<pool>-<inputs>, holding
    the time, under the state directory before cassini-2i57.17; the
    command reads the same file."""
    world.salesagent()
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    marker = world.state / "cassini" / f"rebake-failed-burst-{FIXED_TREE_INPUTS}"
    marker.parent.mkdir(parents=True)
    marker.write_text("2026-11-23T03:37:00Z\n")
    before = world.read()

    payload = world.json("bake", "--if-changed", "--apply")

    assert payload["skipped"] == "failed-attempt"
    assert payload["failed_attempt"] == {"inputs": FIXED_TREE_INPUTS, "at": "2026-11-23T03:37:00+00:00"}
    assert world.read() == before


def test_an_up_to_date_pool_clears_its_failed_attempts(world):
    """The cron cleared them on every tick that exited 0: main went back
    to inputs an image already holds."""
    world.salesagent()
    now = datetime.now(timezone.utc)
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, images=[_image("901", now - HOUR, FIXED_TREE_INPUTS)])
    other = world.state / "cassini" / f"rebake-failed-burst-{'d' * 40}"
    other.parent.mkdir(parents=True)
    other.write_text("2026-11-23T03:37:00Z\n")

    payload = world.json("bake", "--if-changed", "--apply")

    assert payload["skipped"] == "up-to-date"
    assert not other.exists()
