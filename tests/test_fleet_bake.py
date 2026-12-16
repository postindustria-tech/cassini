"""`cassini fleet bake`: the fleet server snapshot (cassini-9rx5.6).

A cold fleet server spent about ten billed minutes building images before its
first test (the manual run on 2026-11-22). The bake boots one builder server
from the base Ubuntu image with the fleet's own cloud-init plus a pre-pull of
the stack's base images, waits for it to power itself off, snapshots it, and
deletes it. Servers created from the pool's image then start warm.

Every test but the render tests drives the real CLI, or `bake.bake()` where a
clock has to be injected, against a `CASSINI_FLEET_FAKE` world, with
salesagent a local repository the profile's URL is routed to
(tests/fleet_salesagent.py). FakeProvider
writes each mutation back to the world file, so a test reads what the bake
created, snapshotted, and deleted, and in what order (`events`).

The questions, and the tests that answer them:

    does a dry run change anything?              no server, no image, no deletion
    what does an applied bake leave?             one labelled image, no builder
    is the builder the fleet's to place on?      no: cassini.fleet=builder, never ephemeral
    is the builder deleted when the bake fails?  on a refused snapshot, a timeout,
                                                 an image never ready, and SIGTERM
    which old images are pruned?                 the pool's ready ones past --keep, and its failed
                                                 ones (cassini-9rx5.41); nothing else
    an image the provider gives up on?           the bake stops waiting at once; image and builder deleted
    a builder left by a killed bake?             swept once past its own deadline label, or
                                                 without a readable one, past the longest budget
                                                 any bake can have, whatever this bake's own
                                                 (cassini-2i57.27)
    and another pool's builder?                  never: the pool is part of the rule (cassini-2i57.4)
    an image still written after its bake?       pruned once no bake can still wait on it, by the
                                                 next bake and by reconcile, which reports it stuck
                                                 (cassini-2i57.27)
    --timeout-minutes?                           at most 300 (cassini-2i57.27)
    an AWS pool? (cassini-9rx5.39)               baked too, on an on-demand stop-on-shutdown builder;
                                                 one stopped by anything but itself is never imaged
    which image does a new server boot from?     the newest ready one the pool names
    what does the builder's cloud-init do?       pulls the pool's images, pre-builds salesagent, seals,
                                                 powers off
    which kernel arguments? (cassini-2i57.20)    Hetzner: spec_rstack_overflow=off after the image's own,
                                                 checked in grub.cfg before the pre-build; AWS: none, its
                                                 boot configuration untouched
    which salesagent? (cassini-9rx5.41)          the head of the branch salesagent's profile names
                                                 (cassini-2i57.17, tests/test_fleet_rebake.py), checked
                                                 in the guest against the commit; both on the image
    --if-changed?                                nothing baked while the newest ready image has the inputs
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

from cassini.fleet import bake, fake
from tests import fleet_cassini, fleet_keys
from tests.fleet_cassini import FINGERPRINT
from tests.fleet_cassini import source as supervisor_source
from tests.fleet_salesagent import FIXED_TREE_INPUTS, Salesagent, repo_url
from tests.fleet_salesagent import source as salesagent_source
from tests.fleet_world import World, code, stamp

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
# The longest any bake can own its builder or wait on its image
# (cassini-2i57.27): twice the 300-minute ceiling of --timeout-minutes plus
# ten minutes. A builder with no deadline label it can read, and an image
# still being written, are no live bake's past it, and not before.
LONGEST_BAKE = timedelta(minutes=2 * 300 + 10)
# Older than that: a builder without a readable deadline is stale.
PAST_ANY_BAKE = 11 * HOUR
# The Tailscale auth key the world's key file holds (tests/fleet_keys.py).
KEY = fleet_keys.AUTHKEY
DEFAULT_PREPULL = (
    "python:3.12-slim",
    "postgres:17-alpine",
    "nginx:stable",
    "node:20-bookworm-slim",
    "ghcr.io/astral-sh/uv",
    "docker/dockerfile:1.4",
)


# The source a test hands bake.bake() or builder_user_data() itself, rather
# than have the command resolve one: salesagent's profile at a placeholder
# commit. INPUTS is also the digest a CLI bake resolves from the stand-in's
# own tree (tests/fleet_salesagent.py), so an image labelled with it is up to
# date for every CLI bake here until a test moves an input.
COMMIT = "0123456789abcdef0123456789abcdef01234567"
INPUTS = FIXED_TREE_INPUTS
SRC = salesagent_source(COMMIT, INPUTS)
# The supervisor source a test hands along (cassini-2i57.19): a placeholder
# commit and fingerprint, as SRC holds salesagent's.
SUPER = fleet_cassini.source()


@pytest.fixture(autouse=True)
def salesagent(world) -> Salesagent:
    """The repository every CLI bake here resolves its source from."""
    return world.salesagent()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _image(id_: str, created: datetime, *, pool: str | None = "burst", fleet: str | None = "image", **over) -> dict:
    labels = {}
    if fleet is not None:
        labels["cassini.fleet"] = fleet
    if pool is not None:
        labels["cassini.pool"] = pool
    raw = {
        "id": id_,
        "description": "cassini-box",
        "created_at": created.isoformat(),
        "labels": labels,
        "ready": True,
    }
    raw.update(over)
    return raw


def _builder(id_: str, name: str, created: datetime, *, fleet: str = "builder", pool: str = "burst") -> dict:
    return {
        "id": id_,
        "name": name,
        "server_type": "cpx62",
        "location": "hel1",
        "status": "running",
        "created_at": created.isoformat(),
        "labels": {"cassini.fleet": fleet, "cassini.pool": pool},
    }


# The statuses a newly created builder reports on successive listings: it
# boots, runs its cloud-init, and powers itself off.
BOOTS_AND_POWERS_OFF = ["initializing", "running", "running", "off"]


def _fast(**kwargs):
    """bake.bake() with a clock that advances a minute per sleep, so a
    timeout path runs in microseconds whatever the poll interval."""
    clock = {"t": 0.0}

    def sleep(seconds: float) -> None:
        clock["t"] += 60.0

    kwargs.setdefault("source", SRC)
    kwargs.setdefault("supervisor", SUPER)
    return bake.bake(clock=lambda: clock["t"], sleep=sleep, **kwargs)


# --- the dry run -------------------------------------------------------------


def test_a_dry_run_changes_nothing_and_says_what_it_would_do(world):
    world.make(images=[_image("901", _now() - 3 * HOUR)])
    before = world.read()

    result = world.cli("bake")

    assert result.exit_code == 0, result.output
    assert world.read() == before
    out = result.stdout
    assert "ubuntu-24.04" in out and "cassini-box" in out
    for image in DEFAULT_PREPULL:
        assert image in out
    assert "dry run" in out and "--apply" in out
    assert KEY not in out


def test_the_dry_run_json_names_the_builder_the_image_and_the_pulls(world):
    world.make()
    payload = world.json("bake")
    assert payload["applied"] is False
    assert payload["pool"] == "burst"
    assert payload["builder"]["base_image"] == "ubuntu-24.04"
    assert payload["builder"]["server_types"] == ["cpx62", "ccx53"]
    assert payload["builder"]["locations"] == ["hel1", "fsn1"]
    assert payload["builder"]["labels"]["cassini.fleet"] == "builder"
    assert payload["description"] == "cassini-box"
    assert payload["image_labels"]["cassini.fleet"] == "image"
    assert payload["image_labels"]["cassini.pool"] == "burst"
    assert payload["prepull_images"] == list(DEFAULT_PREPULL)
    assert payload["baked_image"] is None and payload["error"] is None


def test_the_pool_names_its_own_pre_pull_list(world):
    world.make(world.pool(extra='prepull_images = ["python:3.13-slim", "redis:7"]'))
    payload = world.json("bake")
    assert payload["prepull_images"] == ["python:3.13-slim", "redis:7"]


@pytest.mark.parametrize("value", ['"python:3.12-slim"', "[1, 2]", '[""]'])
def test_a_pre_pull_list_that_is_not_a_list_of_names_is_refused(world, value):
    world.make(world.pool(extra=f"prepull_images = {value}"))
    result = world.cli("bake")
    assert result.exit_code == 2
    assert "prepull_images" in result.output


def test_a_pre_pull_name_a_shell_would_read_as_a_command_is_refused(world):
    """The names go into the builder's cloud-init shell script."""
    world.make(world.pool(extra='prepull_images = ["python:3.12; rm -rf /"]'))
    before = world.read()
    result = world.cli("bake", "--apply")
    assert result.exit_code != 0
    assert "prepull_images" in result.output
    assert world.read() == before


# --- an applied bake ------------------------------------------------------------


def _supervisor_build_event(name: str) -> str:
    """The event a fake-world bake records for the supervisor image it
    built on the builder called `name` (cassini-2i57.19): the bake's ask,
    the alias it reached the builder by and the fingerprint its source
    resolved -- the same source a launch's own check reads, so the world's
    stand-in answers for it."""
    from cassini import srccache
    from cassini.fingerprint import image_fingerprint
    from cassini.fleet import domain

    return f"supervisor-build {domain.alias_for(name)} {image_fingerprint(root=srccache.resolved_source_root())}"


def test_an_applied_bake_leaves_one_labelled_image_and_no_builder(world):
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    started = _now()

    result = world.cli("bake", "--apply")

    assert result.exit_code == 0, result.output
    state = world.read()
    assert state["servers"] == []
    [created] = state["created"]
    [image] = state["images"]
    assert image["description"] == "cassini-box"
    assert image["from_server"] == created["id"]
    labels = image["labels"]
    assert (labels["cassini.fleet"], labels["cassini.pool"]) == ("image", "burst")
    assert abs(int(labels["cassini.created-at"]) - started.timestamp()) <= 60
    # The supervisor image is built on the builder over ssh, before the
    # snapshot; the snapshot is taken, and finished, before the builder
    # goes.
    assert state["events"] == [
        _supervisor_build_event(created["name"]),
        f"snapshot {created['id']}",
        f"delete {created['id']}",
    ]
    assert image["id"] in result.stdout


def test_the_builder_boots_the_base_image_and_is_never_a_fleet_server(world):
    """A builder labelled ephemeral would be placed on, probed, and reaped
    by the reconcile cron in the middle of its own bake."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    assert world.cli("bake", "--apply").exit_code == 0
    [created] = world.read()["created"]
    assert created["image"] == "ubuntu-24.04"
    assert created["labels"]["cassini.fleet"] == "builder"
    assert created["labels"]["cassini.pool"] == "burst"
    assert created["server_type"] == "cpx62" and created["location"] == "hel1"
    assert created["name"].startswith("bake-burst-")
    assert created["firewalls"] == ["fleet-deny-in"] and created["ssh_keys"] == ["maintainer"]


def test_server_type_names_the_builder_type(world):
    """A snapshot boots only on a type with at least the builder's disk, so
    the operator picks the pool's smallest."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    assert world.cli("bake", "--apply", "--server-type", "ccx13").exit_code == 0
    [created] = world.read()["created"]
    assert created["server_type"] == "ccx13"


def test_the_fake_world_never_holds_the_auth_key(world):
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    result = world.cli("bake", "--apply")
    assert result.exit_code == 0, result.output
    assert KEY not in world.path.read_text() and KEY not in result.output


# --- the builder is deleted on every exit path ---------------------------------


def test_a_refused_snapshot_still_deletes_the_builder(world):
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, snapshot_fail="image quota exceeded")

    result = world.cli("bake", "--apply")

    assert result.exit_code == 1
    state = world.read()
    assert state["servers"] == [] and state["images"] == []
    [created] = state["created"]
    assert state["deleted"] == [created["id"]]
    assert "image quota exceeded" in result.output


def test_a_builder_that_first_reports_failed_is_deleted_before_supervisor_build(world):
    world.make(boot_statuses=["failed", "running", "off"])

    result = world.cli("bake", "--apply", "--timeout-minutes", "1")

    assert result.exit_code == 1, result.output
    assert "went failed" in result.output
    [builder] = world.created()
    assert world.read()["events"] == [f"delete {builder['id']}"]
    assert not world.images() and not world.read()["servers"]


def test_a_builder_initially_off_is_imaged_only_after_running(world):
    world.make(boot_statuses=["off", "off", "running", "off"])

    result = world.cli("bake", "--apply")

    assert result.exit_code == 0, result.output
    assert "running" in result.output
    assert len(world.images()) == 1


def test_a_builder_that_never_powers_off_is_deleted_at_the_timeout(world):
    """Its cloud-init failed, so the condition on its power-off never held."""
    world.make(boot_statuses=["initializing", "running"])

    done = _fast(apply=True, timeout_s=600)

    assert done.error is not None and "power" in done.error
    state = world.read()
    assert state["servers"] == [] and state["images"] == []
    assert state["deleted"] == [state["created"][0]["id"]]
    assert done.builder_deleted


def test_an_image_never_ready_is_deleted_with_the_builder(world):
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, snapshot_ready=False)

    done = _fast(apply=True, timeout_s=600)

    assert done.error is not None
    state = world.read()
    assert state["servers"] == [] and state["images"] == []
    [created] = state["created"]
    assert f"delete {created['id']}" in state["events"]
    assert done.builder_deleted


def test_a_builder_that_vanished_mid_bake_is_an_error_not_a_hang(world):
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)

    def gone(seconds: float) -> None:
        state = world.read()
        state["servers"] = []
        world.path.write_text(json.dumps(state))

    done = bake.bake(source=SRC, supervisor=SUPER, apply=True, timeout_s=600, clock=lambda: 0.0, sleep=gone)
    assert done.error is not None and "no longer" in done.error


def test_sigterm_mid_bake_deletes_the_builder(world):
    """A bake stopped by its terminal or a supervisor still deletes the
    server it is paying for."""
    world.make(boot_statuses=["initializing", "running"])
    previous = signal.getsignal(signal.SIGTERM)

    done = bake.bake(
        source=SRC,
        supervisor=SUPER,
        apply=True,
        timeout_s=600,
        clock=lambda: 0.0,
        sleep=lambda s: signal.raise_signal(signal.SIGTERM),
    )

    assert done.error is not None and "SIGTERM" in done.error
    state = world.read()
    assert state["servers"] == [] and state["deleted"] == [state["created"][0]["id"]]
    assert signal.getsignal(signal.SIGTERM) == previous


# --- a signal never vanishes into a handler (cassini-2i57.9, the review's PP-01) ---


def _signalled_in_delete(monkeypatch, *, which) -> list[str]:
    """SIGTERM sent from inside the provider's delete_server, before it
    deletes, for each server id `which(id)` picks: a signal arriving while
    the bake waits on that call. Returns the ids it was sent for."""
    deleting = fake.FakeProvider.delete_server
    sent: list[str] = []

    def delete_server(self, condemned):
        # A plain id before cassini-2i57.9, a Condemned after it.
        sid = getattr(condemned, "server_id", condemned)
        if which(sid):
            sent.append(sid)
            signal.raise_signal(signal.SIGTERM)
        return deleting(self, condemned)

    monkeypatch.setattr(fake.FakeProvider, "delete_server", delete_server)
    return sent


def test_sigterm_during_the_stale_sweep_creates_no_builder_and_names_the_signal(world, monkeypatch):
    """The stop used to be a RuntimeError, caught by the sweep's own
    `except Exception` as one more leftover: the bake went on, created a
    builder, and ignored every later signal."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, servers=[_builder("201", "bake-burst-1", _now() - PAST_ANY_BAKE)])
    sent = _signalled_in_delete(monkeypatch, which=lambda sid: sid == "201")
    previous = signal.getsignal(signal.SIGTERM)

    done = _fast(apply=True, timeout_s=600)

    assert sent == ["201"]
    assert done.error is not None and "SIGTERM" in done.error, done
    assert done.builder is None and world.read().get("created", []) == [], done
    assert signal.getsignal(signal.SIGTERM) == previous


def test_sigterm_during_the_clean_up_delete_still_deletes_the_builder(world, monkeypatch):
    """The handler records a signal while the clean-up runs and raises
    nothing, so the delete it arrived in goes through. The bake then stops
    there, and says so: nothing is pruned."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    sent = _signalled_in_delete(monkeypatch, which=lambda sid: True)

    done = _fast(apply=True, timeout_s=600)

    [created] = world.read()["created"]
    assert sent == [created["id"]]
    assert done.builder_deleted, done
    assert world.read()["servers"] == [] and world.deleted() == [created["id"]]
    assert done.error is not None and "SIGTERM" in done.error, done
    assert done.pruned == ()


def test_sigterm_while_recording_the_builder_still_deletes_it(world, monkeypatch):
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    monkeypatch.setattr(bake.service, "remember_billing_builder", lambda *_a: signal.raise_signal(signal.SIGTERM))

    result = world.cli("bake", "--apply")

    assert result.exit_code == 1 and "SIGTERM" in result.output, result.output
    [builder] = world.created()
    assert world.deleted() == [builder["id"]]
    assert not world.images()


def test_sigterm_while_the_bake_reports_its_new_builder_still_deletes_it(world):
    """The line that names the builder just created is printed before the
    bake's clean-up starts guarding it: a stop there left the builder
    billing (the review of cassini-2i57.9's merge)."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)

    def progress(line: str) -> None:
        if line.startswith("created builder"):
            signal.raise_signal(signal.SIGTERM)

    done = _fast(apply=True, timeout_s=600, on_progress=progress)

    [created] = world.read()["created"]
    assert done.builder_deleted and world.deleted() == [created["id"]], done
    assert done.error is not None and "SIGTERM" in done.error, done


_AFTER_THE_CLEAN_UP = """
import json, os, signal, sys, time
from cassini import profile
from cassini.fleet import bake, fake
from cassini.fleet.ports import SupervisorSource

declared = profile.for_bake()
# A placeholder supervisor source (cassini-2i57.19): this child passes its
# own, as the test does, so nothing here reads a repository.
supervisor = SupervisorSource(root="/a-checkout-of-cassini-main", fingerprint="0123456789abcdef")

deleting = fake.FakeProvider.delete_server

def delete_server(self, condemned):
    signal.raise_signal(signal.SIGTERM)
    return deleting(self, condemned)

fake.FakeProvider.delete_server = delete_server
clock = {"t": 0.0}
done = bake.bake(
    source=bake.Source(sys.argv[1], sys.argv[2], declared.bake, declared.name), supervisor=supervisor,
    apply=True, timeout_s=600, clock=lambda: clock["t"], sleep=lambda s: clock.__setitem__("t", clock["t"] + 60.0),
)
print(json.dumps({"deleted": done.builder_deleted, "error": done.error}), flush=True)
os.kill(os.getpid(), signal.SIGTERM)
time.sleep(10)
print("still running after the second SIGTERM", flush=True)
"""


def test_a_second_sigterm_after_the_clean_up_ends_the_process(world):
    """The first SIGTERM arrives in the clean-up's delete and is recorded;
    the builder is deleted. Once the clean-up is over, the process's own
    handler is back, and a second SIGTERM ends it."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)

    ran = subprocess.run(
        [sys.executable, "-c", _AFTER_THE_CLEAN_UP, COMMIT, INPUTS],
        capture_output=True,
        text=True,
        timeout=60,
        env=dict(os.environ),
        cwd=world.tmp,
    )

    assert ran.returncode == -signal.SIGTERM, (ran.returncode, ran.stdout, ran.stderr)
    [line] = ran.stdout.splitlines()
    said = json.loads(line)
    assert said["deleted"] is True and "SIGTERM" in said["error"], said


# --- the bake deletes through the gate (cassini-2i57.9) -------------------------


def test_a_stale_builder_owned_again_before_the_bake_deletes_it_is_kept(world, monkeypatch):
    """The plan lists a stale builder; before the bake deletes it, its
    labels say a bake owns it until an hour from now. The gate lists the
    builders again at its own clock and keeps it. The builder is younger
    than the longest bake (cassini-2i57.27 caps any deadline there) and
    stale only by its deadline label, which the bake that owns it renews."""
    now = _now()
    owned = _builder("201", "bake-burst-1", now - 5 * HOUR)
    owned["labels"]["cassini.deadline"] = stamp(now - MINUTE)
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, servers=[owned])
    listed = fake.FakeProvider.list_servers
    changed: list[bool] = []

    def list_servers(self, label_selector):
        servers = listed(self, label_selector)
        if "cassini.fleet=builder" in label_selector and not changed:
            changed.append(True)
            state = world.read()
            [raw] = [s for s in state["servers"] if s["id"] == "201"]
            raw["labels"]["cassini.deadline"] = stamp(now + HOUR)
            world.path.write_text(json.dumps(state))
        return servers

    monkeypatch.setattr(fake.FakeProvider, "list_servers", list_servers)

    done = _fast(apply=True, timeout_s=600)

    assert [b.outcome.code.value for b in done.swept if b.outcome] == ["kept"] and "201" not in world.deleted(), done
    assert "201" in {s["id"] for s in world.read()["servers"]}


def test_a_builder_taken_out_of_the_fleet_during_the_bake_is_not_deleted(world, monkeypatch):
    """An operator relabels the builder to keep it while the bake waits.
    Listed again before the clean-up's delete, it is no longer the pool's
    builder: the bake does not delete it, and says it is left."""
    world.make(boot_statuses=["initializing", "running", "running", "running"])

    def relabel(seconds: float) -> None:
        state = world.read()
        for raw in state["servers"]:
            raw["labels"]["cassini.fleet"] = "kept-by-hand"
        world.path.write_text(json.dumps(state))

    done = bake.bake(source=SRC, supervisor=SUPER, apply=True, timeout_s=600, clock=lambda: 0.0, sleep=relabel)

    [created] = world.read()["created"]
    assert world.deleted() == [] and created["id"] in {s["id"] for s in world.read()["servers"]}
    assert not done.builder_deleted and done.failed, done
    assert any(created["id"] in line for line in done.leftovers), done.leftovers


def test_a_create_refused_for_stock_leaves_nothing_to_delete(world):
    world.make(out_of_stock=[["cpx62", "hel1"], ["cpx62", "fsn1"], ["ccx53", "hel1"], ["ccx53", "fsn1"]])
    result = world.cli("bake", "--apply")
    assert result.exit_code == 1
    assert "no stock" in result.output
    state = world.read()
    assert state["servers"] == [] and state.get("deleted") is None and state["images"] == []


# --- refusals before anything is created ----------------------------------------


@pytest.mark.parametrize("image", ["ubuntu-24.04", "123456"])
def test_a_pool_image_that_names_a_fixed_image_is_refused(world, image):
    """The snapshot takes the pool image as its description. Baking under the
    base image's own name, or under an id, would shadow that image."""
    world.make(world.pool(image=image), boot_statuses=BOOTS_AND_POWERS_OFF)
    before = world.read()
    result = world.cli("bake", "--apply")
    assert result.exit_code == 2
    assert "image" in result.output
    assert world.read() == before


def test_a_missing_key_file_is_refused_before_a_server_exists(world):
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    (world.tmp / "authkey").unlink()
    result = world.cli("bake", "--apply")
    assert result.exit_code != 0
    assert "authkey" in result.output
    assert world.read().get("created") is None


def test_no_pool_is_a_configuration_error(world):
    world.make('[[machine]]\nname = "worker-a-vm"\nmax_runs = 3\n')
    result = world.cli("bake")
    assert result.exit_code == 2
    assert "[pool]" in result.output


def test_no_configuration_is_exit_2(world):
    world.make()
    world.config.unlink()
    result = world.cli("bake")
    assert result.exit_code == 2


# --- which pool (cassini-9rx5.18) -----------------------------------------------------

AWS_POOL = """
[[pool]]
name = "spot"
provider = "aws"
profile = "cassini-fleet"
market = "spot"
max_servers = 2
runs_per_server = 1
server_types = ["m7a.12xlarge"]
locations = ["eu-central-1a"]
image = "cassini-box"
archive_root = "/srv/fleet-archive"
"""


def test_with_several_pools_the_bake_serves_the_hetzner_one(world):
    """The AWS pool comes first here; the bake still bakes for the Hetzner
    pool, the one it can make an image for."""
    world.make(AWS_POOL + world.pool().replace("[pool]", "[[pool]]"), boot_statuses=BOOTS_AND_POWERS_OFF, keys=False)
    payload = world.json("bake")
    assert payload["pool"] == "burst" and payload["error"] is None


def test_pool_names_the_pool_to_bake_for(world):
    second = world.pool().replace("[pool]", "[[pool]]").replace('name = "burst"', 'name = "burst2"')
    world.make(world.pool().replace("[pool]", "[[pool]]") + second, boot_statuses=BOOTS_AND_POWERS_OFF)
    payload = world.json("bake", "--pool", "burst2")
    assert payload["pool"] == "burst2"
    assert payload["builder"]["labels"]["cassini.pool"] == "burst2"


def _aws_pool(world: World) -> str:
    """AWS_POOL with the key files a builder's cloud-init reads."""
    return AWS_POOL + (
        f'tailscale_authkey_file = "{world.tmp / "authkey"}"\nidentity_file = "{world.tmp / "fleet-key"}"\n'
    )


# What an EC2 builder reports on successive listings (aws.py's words): it
# launches, runs its cloud-init, and its own power-off stops it.
AWS_BOOTS_AND_POWERS_OFF = ["pending", "running", "running", "off"]


def test_an_aws_pool_is_baked_with_an_on_demand_builder_that_stops_on_shutdown(world):
    """cassini-9rx5.39: the AWS adapter images a stopped builder, so an AWS
    pool bakes like a Hetzner one. Its builder is the provider's own kind
    (create_builder): on EC2, on-demand whatever the pool's market, from the
    template that stops on shutdown."""
    world.make(world.pool().replace("[pool]", "[[pool]]") + _aws_pool(world), boot_statuses=AWS_BOOTS_AND_POWERS_OFF)

    result = world.cli("bake", "--pool", "spot", "--apply")

    assert result.exit_code == 0, result.output
    state = world.read()
    [created] = state["created"]
    assert (created["provider"], created["pool"], created["builder"]) == ("aws", "spot", True)
    assert (created["market"], created["shutdown"]) == ("on-demand", "stop")
    assert created["image"] == "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
    [image] = state["images"]
    assert (image["provider"], image["from_server"], image["description"]) == ("aws", created["id"], "cassini-box")
    assert state["events"] == [
        _supervisor_build_event(created["name"]),
        f"snapshot {created['id']}",
        f"delete {created['id']}",
    ]
    assert KEY not in world.path.read_text() and KEY not in result.output


def test_a_configuration_with_only_aws_pools_bakes_its_first_pool(world):
    world.make(_aws_pool(world), boot_statuses=AWS_BOOTS_AND_POWERS_OFF)
    payload = world.json("bake")
    assert payload["pool"] == "spot" and payload["error"] is None
    assert payload["builder"]["base_image"].startswith("/aws/service/canonical/ubuntu/server/24.04/")


def test_a_builder_stopped_but_not_by_itself_is_deleted_at_once_and_nothing_is_snapshotted(world):
    """aws.py lists a stop by anything but the guest's own OS as `stopped`,
    not `off` (cassini-9rx5.39): its disk was not sealed, so the bake fails
    without waiting out its deadline."""
    world.make(_aws_pool(world), boot_statuses=["pending", "running", "stopped"])

    done = _fast(apply=True, timeout_s=3600)

    assert done.error is not None and "own operating system" in done.error
    state = world.read()
    assert state["images"] == [] and state["servers"] == []
    assert state["deleted"] == [state["created"][0]["id"]]
    assert "snapshot" not in " ".join(state.get("events", []))


def test_an_unknown_pool_name_is_refused_naming_the_pools(world):
    world.make()
    result = world.cli("bake", "--pool", "nope")
    assert result.exit_code == 2
    assert "nope" in result.output and "burst" in result.output


# --- pruning ----------------------------------------------------------------------


def test_the_pools_older_ready_images_past_keep_are_pruned_and_nothing_else(world):
    now = _now()
    world.make(
        boot_statuses=BOOTS_AND_POWERS_OFF,
        images=[
            _image("901", now - 4 * HOUR),
            _image("902", now - 3 * HOUR),
            _image("903", now - 2 * HOUR),
            # Still being written, perhaps by another bake: not ranked, not deleted.
            _image("904", now - HOUR, ready=False),
            _image("905", now - 5 * HOUR, pool="other"),
            _image("906", now - 5 * HOUR, fleet=None, pool=None),
            _image("907", now - 5 * HOUR, fleet="rescue"),
        ],
    )

    payload = world.json("bake", "--apply", "--keep", "2")

    assert payload["error"] is None, payload
    new = payload["baked_image"]["id"]
    assert sorted([i["id"] for i in payload["pruned"]]) == ["901", "902"]
    assert set(world.images()) == {new, "903", "904", "905", "906", "907"}
    events = world.read()["events"]
    assert events.index("delete-image 901") > events.index(f"snapshot {payload['builder']['server_id']}")


def test_the_dry_run_names_what_it_would_prune(world):
    now = _now()
    world.make(images=[_image("901", now - 4 * HOUR), _image("902", now - 3 * HOUR)])
    payload = world.json("bake", "--keep", "2")
    assert payload["would_prune"] == ["901"]
    assert set(world.images()) == {"901", "902"}


def test_a_failed_bake_prunes_nothing(world):
    now = _now()
    world.make(
        boot_statuses=BOOTS_AND_POWERS_OFF,
        snapshot_fail="refused",
        images=[_image("901", now - 4 * HOUR), _image("902", now - 3 * HOUR)],
    )
    assert world.cli("bake", "--apply", "--keep", "1").exit_code == 1
    assert set(world.images()) == {"901", "902"}


# --- an image still being written after its bake (cassini-2i57.27) ------------------------
#
# A bake waits on its image for at most its --timeout-minutes, then deletes
# it if it is not ready. A bake killed outright, or a delete the provider
# refused, leaves the image being written with no bake to wait on it, and
# before this nothing ever deleted or reported it. The image records no
# timeout, so it is no live bake's only past the longest budget any bake can
# have after its creation.


def _images_still_written(now: datetime) -> list[dict]:
    return [
        _image("901", now - 3 * HOUR),
        # Still being written a minute past the longest bake: stuck.
        _image("902", now - LONGEST_BAKE - MINUTE, ready=False),
        # A minute inside it: a bake given the longest timeout may still wait on it.
        _image("903", now - LONGEST_BAKE + MINUTE, ready=False),
        # Another pool's, and one without the fleet's labels: never touched.
        _image("904", now - 2 * LONGEST_BAKE, ready=False, pool="other"),
        _image("905", now - 2 * LONGEST_BAKE, ready=False, fleet=None, pool=None),
    ]


def test_the_next_bake_prunes_an_image_stuck_in_writing_and_keeps_one_a_bake_may_still_wait_on(world):
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, images=_images_still_written(_now()))

    dry = world.json("bake")
    assert dry["would_prune"] == ["902"]
    assert set(world.images()) == {"901", "902", "903", "904", "905"}, "a dry run deleted an image"

    payload = world.json("bake", "--apply")

    assert payload["error"] is None, payload
    assert [i["id"] for i in payload["pruned"]] == ["902"]
    assert set(world.images()) == {payload["baked_image"]["id"], "901", "903", "904", "905"}


def test_reconcile_reports_an_image_stuck_in_writing_and_deletes_it_only_with_apply(world):
    """Reconcile runs every two minutes, and a bake may be days away. A
    ready image is the bake's prune's to judge, and a failed one the next
    bake's; reconcile deletes only the image no bake can wait on any more,
    and the look that finds it exits 1, saying so."""
    now = _now()
    failed = _image("906", now - 2 * LONGEST_BAKE, ready=False, failed=True)
    world.make(images=[*_images_still_written(now), failed])

    dry = world.cli("reconcile", "--json")

    assert dry.exit_code == 1, dry.output
    judged = {i["id"]: i for i in json.loads(dry.stdout)["images"]}
    assert set(judged) == {"901", "902", "903", "906"}, "listed an image that is not the pool's"
    stuck = judged["902"]
    assert (stuck["verdict"]["action"], stuck["verdict"]["rule"], stuck["stuck"], code(stuck)) == (
        "delete",
        "stuck",
        True,
        None,
    )
    created = datetime.fromisoformat(stuck["created_at"])
    assert datetime.fromisoformat(stuck["stuck_at"]) == created + LONGEST_BAKE
    assert [(judged[i]["verdict"]["action"], judged[i]["stuck"]) for i in ("901", "903", "906")] == [
        ("keep", False)
    ] * 3
    assert set(world.images()) == {"901", "902", "903", "904", "905", "906"}, "a dry run deleted an image"
    text = world.cli("reconcile")
    assert text.exit_code == 1, text.output
    flat = text.stdout.replace("\n", " ")
    assert "image 902" in flat and "stuck" in flat and "image 903" not in flat

    applied = world.cli("reconcile", "--apply", "--json")

    assert applied.exit_code == 1, applied.output
    assert code({i["id"]: i for i in json.loads(applied.stdout)["images"]}["902"]) == "done"
    assert world.read()["events"] == ["delete-image 902"]
    assert set(world.images()) == {"901", "903", "904", "905", "906"}
    again = world.cli("reconcile", "--apply")
    assert again.exit_code == 0, again.output
    assert world.read()["events"] == ["delete-image 902"]


def test_an_image_listing_that_fails_is_reported_and_fails_reconcile(world):
    world.make(image_list_errors={"burst": "HTTP 503"})

    result = world.cli("reconcile", "--json")

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["images"] == [] and "HTTP 503" in payload["image_errors"]["burst"]


# --- builders a killed bake left behind ----------------------------------------------


def test_the_builder_carries_its_deadline_twice_the_timeout_after_its_creation(world):
    """cassini-9rx5.33, moved to cassini-9rx5.39: the sweep and the next bake
    read when no live bake can still own the builder from the builder."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    assert world.cli("bake", "--apply", "--timeout-minutes", "90").exit_code == 0
    [created] = world.read()["created"]
    labels = created["labels"]
    assert int(labels["cassini.deadline"]) == int(labels["cassini.created-at"]) + 2 * 90 * 60 + 10 * 60


def test_a_labelled_builder_is_stale_past_its_own_deadline_not_past_this_bakes_budget(world):
    """A builder from a bake with a longer --timeout-minutes is still its
    bake's until its own deadline; one past it is stale however young. One
    without the label falls back to the longest budget any bake can have,
    not to this bake's (cassini-2i57.27: 213 was five hours old, stale by
    the 75-minute default's budget, and is now older than any bake's)."""
    now = _now()

    def labelled(id_: str, name: str, created: datetime, deadline: datetime) -> dict:
        raw = _builder(id_, name, created)
        raw["labels"]["cassini.deadline"] = stamp(deadline)
        return raw

    world.make(
        servers=[
            labelled("211", "bake-burst-long", now - 5 * HOUR, now + HOUR),
            labelled("212", "bake-burst-short", now - timedelta(minutes=20), now - timedelta(minutes=1)),
            _builder("213", "bake-burst-old", now - PAST_ANY_BAKE),
            _builder("214", "bake-burst-young", now - timedelta(minutes=2)),
        ],
    )

    payload = world.json("bake")

    assert sorted([b["server_id"] for b in payload["stale_builders"]]) == ["212", "213"]


def test_a_builder_left_past_the_bake_budget_is_swept_and_a_live_one_is_not(world):
    """Past the longest budget any bake can have, with no deadline label
    (cassini-2i57.27: five hours old before, stale by the default budget)."""
    now = _now()
    world.make(
        boot_statuses=BOOTS_AND_POWERS_OFF,
        servers=[
            _builder("201", "bake-burst-1", now - PAST_ANY_BAKE),
            _builder("202", "bake-burst-2", now - timedelta(minutes=2)),
            _builder("203", "bake-other-1", now - PAST_ANY_BAKE, pool="other"),
            _builder("204", "burst-1", now - PAST_ANY_BAKE, fleet="ephemeral"),
        ],
    )

    dry = world.json("bake")
    assert [b["server_id"] for b in dry["stale_builders"]] == ["201"]

    payload = world.json("bake", "--apply")

    assert payload["error"] is None, payload
    assert [(b["server_id"], code(b)) for b in payload["stale_builders"]] == [("201", "done")]
    remaining = {s["id"] for s in world.read()["servers"]}
    assert remaining == {"202", "203", "204"}


def _without_a_readable_deadline(now: datetime) -> list[dict]:
    """Builders whose cassini.deadline is missing or not a time, a minute
    either side of the longest budget any bake can have."""
    servers = [
        _builder("221", "bake-burst-a", now - LONGEST_BAKE + MINUTE),
        _builder("222", "bake-burst-b", now - LONGEST_BAKE - MINUTE),
        _builder("223", "bake-burst-c", now - LONGEST_BAKE + MINUTE),
        _builder("224", "bake-burst-d", now - LONGEST_BAKE - MINUTE),
    ]
    for raw in servers[2:]:
        raw["labels"]["cassini.deadline"] = "soon"
    return servers


@pytest.mark.parametrize("timeout", ["5", "75", "300"])
def test_a_builder_without_a_readable_deadline_is_stale_only_past_the_longest_bake_whatever_this_bakes_timeout(
    world, timeout
):
    """cassini-2i57.27: the bake judged such a builder by its own budget, so
    a bake given five minutes a wait called one twenty minutes old stale,
    though another bake given the longest timeout may still own it."""
    world.make(servers=_without_a_readable_deadline(_now()))

    payload = world.json("bake", "--timeout-minutes", timeout)

    assert sorted([b["server_id"] for b in payload["stale_builders"]]) == ["222", "224"]


def test_a_deadline_label_past_the_longest_bake_holds_a_builder_only_that_long(world):
    """cassini-2i57.27 review: the bake honoured a deadline label however far
    ahead it lay. No bake owns its builder past the longest budget any bake
    can have, so a label a month away holds a builder no longer than that."""
    now = _now()

    def labelled(id_: str, name: str, created: datetime) -> dict:
        raw = _builder(id_, name, created)
        raw["labels"]["cassini.deadline"] = stamp(now + 30 * 24 * HOUR)
        return raw

    world.make(
        servers=[
            labelled("231", "bake-burst-a", now - LONGEST_BAKE + MINUTE),
            labelled("232", "bake-burst-b", now - LONGEST_BAKE - MINUTE),
        ]
    )

    payload = world.json("bake")

    assert [b["server_id"] for b in payload["stale_builders"]] == ["232"]


def test_timeout_minutes_takes_at_most_300(world):
    """Four times the 75-minute default (cassini-2i57.27): the longest
    budget a builder without a readable deadline is judged by rests on it."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)

    refused = world.cli("bake", "--apply", "--timeout-minutes", "301")

    assert refused.exit_code == 2, refused.output
    assert "--timeout-minutes" in refused.output and "300" in refused.output
    assert world.read().get("created", []) == [] and world.read()["images"] == []
    payload = world.json("bake", "--timeout-minutes", "300")
    labels = payload["builder"]["labels"]
    assert int(labels["cassini.deadline"]) == int(labels["cassini.created-at"]) + int(LONGEST_BAKE.total_seconds())


def _two_pools(world: World) -> str:
    """Two Hetzner pools, burst and burst2, each with its own builders."""
    first = world.pool().replace("[pool]", "[[pool]]")
    return first + first.replace('name = "burst"', 'name = "burst2"')


class _ListsEveryPoolsBuilders:
    """A provider whose server listing ignores the selector's pool term, as
    a provider with a looser selector, or a listing filtered by fleet kind
    alone, would: every builder, whichever pool it bakes for."""

    def __init__(self, builders: list) -> None:
        self.builders = builders

    def list_servers(self, label_selector: str) -> list:
        return list(self.builders)

    def list_images(self, label_selector: str) -> list:
        return []


def test_a_bake_in_one_pool_never_judges_another_pools_builder_stale(world):
    """cassini-2i57.4: the bake's stale-builder rule is the sweep's, the
    pool term included. Before, the bake judged every builder its listing
    returned, so a bake in burst would have deleted a builder of burst2
    whose own bake was still running past this bake's budget."""
    world.make(_two_pools(world))
    now = _now()
    from cassini.fleet.domain import CloudServer

    def builder(id_: str, pool: str) -> CloudServer:
        return CloudServer(
            id=id_,
            name=f"bake-{pool}-1",
            server_type="cpx62",
            location="hel1",
            status="running",
            created_at=now - PAST_ANY_BAKE,
            labels={"cassini.fleet": "builder", "cassini.pool": pool},
        )

    provider = _ListsEveryPoolsBuilders([builder("301", "burst"), builder("302", "burst2")])

    the_plan, _ = bake.plan(pool_name="burst", source=SRC, supervisor=SUPER, provider=provider, now=now)  # type: ignore[arg-type]

    assert [s.id for s in the_plan.stale_builders] == ["301"]


def test_an_applied_bake_in_one_pool_leaves_the_other_pools_builder_alone(world):
    """Through the CLI, in a two-pool world: the bake for burst sweeps
    burst's stale builder and keeps burst2's, however old."""
    now = _now()
    world.make(
        _two_pools(world),
        boot_statuses=BOOTS_AND_POWERS_OFF,
        servers=[
            _builder("401", "bake-burst-1", now - PAST_ANY_BAKE),
            _builder("402", "bake-burst2-1", now - PAST_ANY_BAKE, pool="burst2"),
        ],
    )

    payload = world.json("bake", "--pool", "burst", "--apply")

    assert payload["error"] is None, payload
    assert [(b["server_id"], code(b)) for b in payload["stale_builders"]] == [("401", "done")]
    assert {s["id"] for s in world.read()["servers"]} == {"402"}


# --- which image a new server boots from -----------------------------------------------


def test_a_new_server_boots_from_the_newest_ready_image_the_pool_names(world):
    """After a bake, `fleet up` creates from the image it just made; a newer
    image still being written cannot boot a server and is passed over."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, images=[_image("901", _now() - 3 * HOUR)])
    baked = world.json("bake", "--apply")
    new = baked["baked_image"]["id"]
    state = world.read()
    state["images"].append(_image("999", _now() + HOUR, ready=False))
    state.pop("boot_statuses")
    world.path.write_text(json.dumps(state))

    up = world.json("up", "--count", "1", "--apply")

    assert [code(s) for s in up["servers"]] == ["done"], up
    [server] = [s for s in world.read()["servers"] if s["labels"]["cassini.fleet"] == "ephemeral"]
    assert server["image"] == "cassini-box"
    assert server["image_id"] == new


# --- the builder's cloud-init ---------------------------------------------------------


def _pool_obj(world: World, **over):
    from cassini.fleet import config

    world.make()
    cfg = config.load()
    assert cfg is not None
    from dataclasses import replace

    [pool] = cfg.pools
    return replace(pool, **over)


def test_the_builders_cloud_init_pulls_into_the_runners_daemon_then_seals_and_powers_off(world):
    text = bake.builder_user_data(_pool_obj(world), "bake-burst-1", SRC, SUPER)

    assert text.startswith("#cloud-config\n")
    assert text.count(KEY) == 1
    # Into the rootless daemon cassini uses on a fleet server, not the
    # rootful one.
    assert f"for image in {' '.join(DEFAULT_PREPULL)}; do" in text
    assert 'su - sacirunner -c "docker --context rootless pull $image"' in text
    # Sealed: a clone must not boot as the builder's tailnet node, with its
    # machine id, or with a done marker its own cloud-init never wrote.
    assert "tailscale logout" in text
    assert "/var/lib/tailscale/tailscaled.state" in text
    assert "/etc/machine-id" in text
    assert "rm -f /var/lib/cassini-fleet-cloud-init-done" in text
    # It powers itself off only once every step above succeeded.
    assert "power_state:" in text and "mode: poweroff" in text
    assert "/run/cassini-fleet-bake-ok" in text
    lines = text.splitlines()
    assert lines.index("power_state:") > max(i for i, line in enumerate(lines) if "rootless pull" in line)


def _bake_step(text: str) -> list[str]:
    """The builder's last runcmd step, the script `sh -ec` runs, as lines."""
    lines = text.splitlines()
    start = lines.index("  - - sh") + 3
    assert lines[start - 1] == "    - |", lines[start - 3 : start]
    end = lines.index("power_state:")
    return [line.removeprefix("      ") for line in lines[start:end]]


def test_the_seal_removes_what_cloud_init_stored_of_the_key_and_the_token(world):
    """cloud-init keeps the user data it booted with, which holds the
    Tailscale auth key and the Hetzner token, under /var/lib/cloud, and
    wrote the token to /etc/cassini-fleet. A snapshot taken with either
    there hands both to every server booted from it, and to anyone who can
    read the image. The seal removes both, after the pulls, and checks they
    are gone before the marker the power-off waits for."""
    step = _bake_step(bake.builder_user_data(_pool_obj(world), "bake-burst-1", SRC, SUPER))

    for line in ("cloud-init clean --logs", "rm -rf /etc/cassini-fleet"):
        assert line in step, f"the seal does not run {line!r}"
    last_pull = max(i for i, line in enumerate(step) if "rootless pull" in line)
    clean = step.index("cloud-init clean --logs")
    removed = step.index("rm -rf /etc/cassini-fleet")
    marker = step.index("touch /run/cassini-fleet-bake-ok")
    assert last_pull < clean < marker and last_pull < removed < marker
    checks = "\n".join(step[max(clean, removed) : marker])
    for path in ("/var/lib/cloud/instance", "/var/lib/cloud/instances", "/etc/cassini-fleet"):
        assert path in checks, f"the seal does not check {path} is gone"
    assert "exit 1" in checks


def test_the_bake_step_is_a_script_sh_can_parse(world, tmp_path):
    """`sh -e` runs it on the builder; a syntax error there would leave a
    builder that never powers off, found only after the bake's timeout."""
    script = tmp_path / "bake-step.sh"
    script.write_text(
        "\n".join(_bake_step(bake.builder_user_data(_pool_obj(world), "bake-burst-1", SRC, SUPER))) + "\n"
    )
    parsed = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True, check=False)
    assert parsed.returncode == 0, parsed.stderr


def test_the_builders_cloud_init_pulls_only_what_the_pool_names(world):
    text = bake.builder_user_data(_pool_obj(world, prepull_images=("redis:7",)), "bake-burst-1", SRC, SUPER)
    [pulls] = [line.strip() for line in text.splitlines() if line.strip().startswith("for image in ")]
    assert pulls == "for image in redis:7; do"


# --- the salesagent pre-build (cassini-9rx5.41) -----------------------------------------
#
# A cold run spends 13-14 minutes building images (cassini-9rx5.8). The bake
# builds salesagent's stack once on the builder, so the image holds the
# BuildKit cache and the creative-agent image a run's own build reuses.

PREBUILD = "/run/cassini-fleet-prebuild.sh"


def _prebuild_script(text: str) -> str:
    """The pre-build the builder's step writes to PREBUILD and runs as the
    runner: the body of its quoted here-document."""
    step = _bake_step(text)
    [opening] = [i for i, line in enumerate(step) if line.startswith(f"cat > {PREBUILD} <<")]
    delimiter = step[opening].rsplit("<<", 1)[1].strip().strip("'")
    end = step.index(delimiter, opening + 1)
    return "\n".join(step[opening + 1 : end]) + "\n"


def test_the_builder_pre_builds_salesagent_as_the_runner_after_the_pulls_and_before_the_seal(world):
    """The seal must see everything the pre-build left: it runs after it.
    And the pre-build runs in the runner's rootless daemon, the one a run
    builds in, not as root."""
    step = _bake_step(bake.builder_user_data(_pool_obj(world), "bake-burst-1", SRC, SUPER))

    run = step.index(f'su - sacirunner -c "sh -eu {PREBUILD}"')
    last_pull = max(i for i, line in enumerate(step) if "rootless pull" in line)
    assert last_pull < run < step.index("tailscale logout || true") < step.index("cloud-init clean --logs")
    assert step.index(f"rm -f {PREBUILD}") < step.index("touch /run/cassini-fleet-bake-ok")
    # A file in /run, a tmpfs: it is never part of the image.
    assert PREBUILD.startswith("/run/")


def test_the_pre_build_logs_in_nowhere_and_carries_no_credential(world):
    """Only public sources, anonymously: nothing it writes can hold a
    credential, and the seal after it is unchanged (cassini-9rx5.27)."""
    text = bake.builder_user_data(_pool_obj(world), "bake-burst-1", SRC, SUPER)
    script = _prebuild_script(text)
    assert "login" not in script and "token" not in script.lower()
    assert KEY not in script and "hcloud-token-placeholder" not in script
    assert f"git fetch -q --depth 1 {repo_url()} {COMMIT}" in script
    # cassini's own repository is private: the bake ships its tree over ssh
    # itself (cassini-2i57.19), so the guest's script never names it and
    # holds nothing that could fetch it.
    assert "maintainer" not in script


class Guest:
    """The builder as the pre-build sees it: the runner's HOME, a `docker`
    that records each call and answers the supervisor image's inspect with
    GUEST_STAMP as its label (cassini-2i57.19), and git reading salesagent
    from the local stand-in through the profile's URL. No daemon, no
    network. `sleep` is a shim, so a wait that never ends fails on its own
    bound instead of running out this harness's timeout."""

    def __init__(self, tmp_path: pathlib.Path, repo: Salesagent, *, stamp: str | None = None) -> None:
        self.repo = repo
        self.home = tmp_path / "sacirunner"
        self.home.mkdir()
        self.bin = tmp_path / "guest-bin"
        self.bin.mkdir()
        self.log = tmp_path / "guest.log"
        self.log.touch()
        self.stamp = stamp
        docker = self.bin / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            # Startup probes precede any checkout; avoid 720 redundant Git
            # processes while still recording the real HEAD for build calls.
            "head=none\n"
            'if [ -e .git ]; then head="$(git rev-parse HEAD 2>/dev/null || echo none)"; fi\n'
            'echo "docker context=${DOCKER_CONTEXT:-} attestations=${BUILDX_NO_DEFAULT_ATTESTATIONS:-} '
            'project=${COMPOSE_PROJECT_NAME:-} head=$head $*" >> "$GUEST_LOG"\n'
            'if [ "$*" = "image inspect adcp-creative-agent" ]; then\n'
            '  grep -q " tag ghcr-pulled adcp-creative-agent$" "$GUEST_LOG" || exit 1\n'
            "fi\n"
            # The supervisor image the bake builds over ssh (cassini-2i57.19):
            # the inspect answers with the label GUEST_STAMP names, as the
            # real daemon's JSON does -- absent when no image arrived.
            'if [ "$*" = "image inspect cassini-supervisor" ]; then\n'
            '  [ -n "${GUEST_STAMP:-}" ] || exit 1\n'
            '  echo "{\\"Config\\": {\\"Labels\\": {\\"cassini.src-fingerprint\\": \\"$GUEST_STAMP\\"}}}"\n'
            "fi\n"
        )
        docker.chmod(0o755)
        (self.bin / "sleep").write_text("#!/bin/sh\nexit 0\n")
        (self.bin / "sleep").chmod(0o755)

    def run(self, script: str) -> subprocess.CompletedProcess[str]:
        path = self.home.parent / "prebuild.sh"
        path.write_text(script)
        git = pathlib.Path(shutil.which("git") or "/usr/bin/git").parent
        env = {
            **self.repo.env(),
            "HOME": str(self.home),
            "PATH": f"{self.bin}:{git}:/usr/bin:/bin",
            "GUEST_LOG": str(self.log),
        }
        if self.stamp is not None:
            env["GUEST_STAMP"] = self.stamp
        for name in ("DOCKER_HOST", "DOCKER_CONTEXT", "COMPOSE_PROJECT_NAME"):
            env.pop(name, None)
        return subprocess.run(
            ["sh", "-eu", str(path)], cwd=self.home, env=env, capture_output=True, text=True, timeout=120, check=False
        )

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines()


def test_the_pre_build_fetches_the_named_commit_and_runs_the_profiles_build_steps_as_a_run_does(
    world, tmp_path, salesagent
):
    """The commit the controller named, checked out, then the build steps
    salesagent's profile declares, run_all_tests.sh's two in its order: its
    creative-agent script, told to pull the pinned image from Prebid's
    GHCR, and the compose build of the runner profile. On the rootless
    daemon, without attestations, under the compose project
    cassini-fleet-bake, as a run builds under its own
    (supervisor.run_environment). The checkout goes after."""
    older = salesagent.commit("an older main", {"uv.lock": "version = 0\n"})
    head = salesagent.commit("main", {"uv.lock": "version = 1\n"})
    assert older != head
    guest = Guest(tmp_path, salesagent, stamp=FINGERPRINT)
    supervisor = supervisor_source(FINGERPRINT)

    done = guest.run(
        _prebuild_script(
            bake.builder_user_data(_pool_obj(world), "bake-burst-1", salesagent_source(head, INPUTS), supervisor)
        )
    )

    assert done.returncode == 0, done.stderr
    calls = guest.calls()
    checkout = guest.home / "cassini-fleet-bake" / "salesagent"
    creative = (
        f"creative-agent-stack build ghcr=ghcr.io/prebid/salesagent/adcp-creative-agent context=rootless pwd={checkout}"
    )
    inspect = (
        f"docker context=rootless attestations=1 project=cassini-fleet-bake head={head} "
        "image inspect adcp-creative-agent"
    )
    build = (
        f"docker context=rootless attestations=1 project=cassini-fleet-bake head={head} "
        "compose -f docker-compose.e2e.yml --profile runner build"
    )
    assert [c for c in calls if c.startswith("creative-agent-stack ")] == [creative]
    assert [c for c in calls if " compose " in c] == [build]
    assert calls.index(creative) < calls.index(inspect) < calls.index(build)
    assert not (guest.home / "cassini-fleet-bake").exists()


def test_the_pre_build_gives_its_checkout_the_modes_the_supervisor_gives_a_runs_tree(world, tmp_path, salesagent):
    """BuildKit keys a COPY on file modes. The supervisor opens every run's
    tree with `chmod -R a+rwX .` before it builds, so a run's lock files are
    0666 (measured live 2026-11-23: a bake checked out 0644 missed the cache
    from `COPY pyproject.toml uv.lock` on). The guest starts here under the
    runner's login umask; the build must see the run's 0666."""
    head = salesagent.commit("main", {"uv.lock": "version = 1\n"})
    guest = Guest(tmp_path, salesagent, stamp=FINGERPRINT)
    docker = guest.bin / "docker"
    docker.write_text(
        docker.read_text().replace(
            "#!/bin/sh\n",
            '#!/bin/sh\ncase "$*" in *" build"*) echo "mode $(ls -l uv.lock | cut -c1-10)" >> "$GUEST_LOG" ;; esac\n',
            1,
        )
    )
    script = _prebuild_script(
        bake.builder_user_data(_pool_obj(world), "bake-burst-1", salesagent_source(head, INPUTS), SUPER)
    )

    done = guest.run("umask 002\n" + script)

    assert done.returncode == 0, done.stderr
    assert "mode -rw-rw-rw-" in guest.calls(), guest.calls()


def test_a_checkout_whose_commit_differs_from_the_label_fails_before_anything_is_built(world, tmp_path, salesagent):
    """The image is labelled with the commit the controller resolved, and
    the inputs digest it computed from that commit's tree (one
    implementation, on the controller: cassini-2i57.17). The guest checks
    the commit it checked out, so the label states what was built. A
    failing step never reaches the seal's power-off marker."""
    guest = Guest(tmp_path, salesagent)

    done = guest.run(
        _prebuild_script(
            bake.builder_user_data(_pool_obj(world), "bake-burst-1", salesagent_source("e" * 40, INPUTS), SUPER)
        )
    )

    assert done.returncode != 0
    assert not [c for c in guest.calls() if " compose " in c or c.startswith("creative-agent-stack")]


def test_a_creative_agent_image_neither_pulled_nor_built_fails_the_step(world, tmp_path, salesagent):
    """The run's compose runs `image: adcp-creative-agent`; a pre-build that
    left none would bake an image every run still builds the agent for."""
    head = salesagent.commit("no image", {"scripts/creative-agent-stack.sh": '#!/usr/bin/env bash\nADCP_PIN="x"\n'})
    guest = Guest(tmp_path, salesagent)

    done = guest.run(
        _prebuild_script(
            bake.builder_user_data(_pool_obj(world), "bake-burst-1", salesagent_source(head, INPUTS), SUPER)
        )
    )

    assert done.returncode != 0
    assert not [c for c in guest.calls() if " compose " in c]


def test_the_pre_build_is_a_script_sh_can_parse(world, tmp_path):
    """`sh -n` on the step reads a here-document as data, so the pre-build
    inside it is parsed on its own."""
    script = tmp_path / "prebuild.sh"
    script.write_text(_prebuild_script(bake.builder_user_data(_pool_obj(world), "bake-burst-1", SRC, SUPER)))
    parsed = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True, check=False)
    assert parsed.returncode == 0, parsed.stderr


def test_the_image_carries_the_salesagent_commit_and_the_inputs_it_was_baked_from(world, salesagent):
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)

    payload = world.json("bake", "--apply")

    assert payload["error"] is None, payload
    [image] = world.read()["images"]
    assert image["labels"]["cassini.salesagent-commit"] == salesagent.head
    assert image["labels"]["cassini.salesagent-inputs"] == INPUTS
    assert (payload["salesagent"]["commit"], payload["salesagent"]["inputs"]) == (salesagent.head, INPUTS)
    assert payload["baked_image"]["labels"]["cassini.salesagent-commit"] == salesagent.head


@pytest.mark.parametrize(
    ("commit", "inputs"),
    [("main", INPUTS), (COMMIT[:12], INPUTS), (COMMIT, INPUTS.upper()), (COMMIT + "; reboot", INPUTS), ("", INPUTS)],
    ids=["a-branch", "short", "upper-case", "shell", "empty"],
)
def test_a_source_that_is_not_two_object_ids_never_reaches_the_builders_script(world, commit, inputs):
    """Both go into the builder's shell script and onto the image as
    labels; a caller that hands the bake its own source is held to the same
    form git gives the command."""
    with pytest.raises(ValueError, match="object id"):
        bake.builder_user_data(_pool_obj(world), "bake-burst-1", salesagent_source(commit, inputs), SUPER)


def _labelled(id_: str, created: datetime, inputs: str | None, **over) -> dict:
    raw = _image(id_, created, **over)
    if inputs is not None:
        raw["labels"]["cassini.salesagent-inputs"] = inputs
        raw["labels"]["cassini.salesagent-commit"] = "a" * 40
    return raw


def test_if_changed_bakes_nothing_while_the_newest_ready_image_has_the_same_inputs(world):
    """The hourly rebake: salesagent main moved, but none of the files a
    run's build reuses the image for did. A newer image still being
    written, or one that failed, is not the newest ready one."""
    now = _now()
    world.make(
        boot_statuses=BOOTS_AND_POWERS_OFF,
        images=[
            _labelled("901", now - 2 * HOUR, INPUTS),
            _labelled("902", now - HOUR, "b" * 40, ready=False),
            _labelled("903", now - HOUR, "c" * 40, failed=True),
        ],
    )
    before = world.read()

    result = world.cli("bake", "--if-changed", "--apply")

    assert result.exit_code == 0, result.output
    assert "up to date" in result.stdout and "901" in result.stdout
    assert world.read() == before
    payload = world.json("bake", "--if-changed", "--apply")
    assert payload["up_to_date"] is True and payload["baked_image"] is None and payload["newest_image"] == "901"


@pytest.mark.parametrize("newest", ["other-inputs", "unlabelled", "none"])
def test_if_changed_bakes_once_the_newest_ready_image_was_built_from_other_inputs(world, newest):
    """An older image with the same inputs does not count: the newest is
    what a server boots. One baked before images carried their inputs
    (cassini-9rx5.41) is a change too."""
    now = _now()
    images = [_labelled("901", now - 3 * HOUR, INPUTS)]
    if newest == "other-inputs":
        images.append(_labelled("902", now - HOUR, "d" * 40))
    elif newest == "unlabelled":
        images.append(_image("902", now - HOUR))
    else:
        images = []
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, images=images)

    payload = world.json("bake", "--if-changed", "--apply")

    assert payload["error"] is None and payload["up_to_date"] is False, payload
    assert payload["baked_image"] is not None
    assert payload["baked_image"]["labels"]["cassini.salesagent-inputs"] == INPUTS


def test_without_if_changed_the_bake_runs_whatever_the_newest_image_holds(world):
    """The nightly rebake: base images and the OS move under a fixed lock."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, images=[_labelled("901", _now() - HOUR, INPUTS)])
    payload = world.json("bake", "--apply")
    assert payload["error"] is None and payload["baked_image"] is not None


# --- the kernel command line (cassini-2i57.20) -----------------------------------------------
#
# The owner's decision (2026-11-23): Hetzner's host gives its Zen 3 guests no
# microcode for the cheap SRSO mitigation, so their kernel reads
# `Vulnerable: Safe RET, no microcode` and pays Safe RET on every kernel
# return; spec_rstack_overflow=off alone cut a fresh ccx63 run about 15%.
# AWS's host mitigates SRSO (`Mitigation: IBPB on VMEXIT only`), so an AWS
# image keeps its default. A kernel argument takes effect only at a boot, so
# it belongs in the baked image, and the builder never reboots: these tests
# prove the step's change to the image's boot configuration and its own
# check of it. What a server booted from the image reads in sysfs is the
# live half of the acceptance (docs/architecture/fleet.md, "Gaps").

SRSO_OFF = "spec_rstack_overflow=off"
# The arguments Hetzner's ubuntu-24.04 boots with, after GRUB's BOOT_IMAGE
# and `root=UUID=... ro` (docs/fleet-measurements/2026-11-22/
# hz-inv-bench-hetzner-asis.txt:3).
HETZNER_ARGS = "consoleblank=0 systemd.show_status=true console=tty1 console=ttyS0"
# Everything the kernel block may touch: the image's boot configuration.
BOOT_CONFIGURATION = ("/etc/default/grub", "/boot/grub/")

# Ubuntu noble's update-grub, for the guest below: grub2 2.12-1ubuntu7.3,
# git.launchpad.net/ubuntu/+source/grub2 at
# f34d2dd17976866b1c0b2e272e5bf1096eceec0b (applied/ubuntu/noble-updates).
# debian/update-grub is `exec grub-mkconfig -o /boot/grub/grub.cfg "$@"`.
# grub-mkconfig sources /etc/default/grub, then each
# /etc/default/grub.d/*.cfg in glob order (util/grub-mkconfig.in:160-169,
# below as they are, less its `Sourcing file` lines), and 10_linux hands the
# default entry "${GRUB_CMDLINE_LINUX} ${GRUB_CMDLINE_LINUX_DEFAULT}"
# (util/grub.d/10_linux.in:500), which linux_entry writes after
# `root=${linux_root_device_thisversion} ro` (:286). With `__READ_GRUB_D__`
# false it is a grub that reads no grub.d file, so its grub.cfg lacks what
# the step added there.
UPDATE_GRUB = """#!/bin/sh
set -e
echo "update-grub $*" >> "$GRUB_LOG"
sysconfdir="$GRUB_ROOT/etc"
if test -f ${sysconfdir}/default/grub ; then
  . ${sysconfdir}/default/grub
fi
if __READ_GRUB_D__; then
for x in ${sysconfdir}/default/grub.d/*.cfg ; do
  if [ -e "${x}" ]; then
    . "${x}"
  fi
done
fi
mkdir -p "$GRUB_ROOT/boot/grub"
args="${GRUB_CMDLINE_LINUX} ${GRUB_CMDLINE_LINUX_DEFAULT}"
printf '\\tlinux\\t%s root=%s ro %s\\n' /boot/vmlinuz-6.8.0-138-generic UUID=ed286e63 "$args" \\
  > "$GRUB_ROOT/boot/grub/grub.cfg"
"""


def _kernel_block(step: list[str]) -> list[str]:
    """The step's kernel command line block: the `if` that holds its
    update-grub, through the `fi` that closes it; no lines for a step that
    runs no update-grub."""
    grubs = [i for i, line in enumerate(step) if line.strip().startswith("update-grub")]
    if not grubs:
        return []
    grub = grubs[0]
    start = max(i for i, line in enumerate(step[:grub]) if line.startswith("if "))
    end = next(i for i in range(grub, len(step)) if step[i] == "fi")
    return step[start : end + 1]


class Grub:
    """A builder's boot configuration as the step's kernel block sees it,
    under a root of its own: the image's /etc/default/grub (and any earlier
    grub.d file, `files`), and update-grub as Ubuntu noble runs it
    (UPDATE_GRUB), recording each call. The block names absolute paths; the
    guest runs it with each one under its root, and refuses a block that
    names a path outside the boot configuration."""

    def __init__(self, tmp_path: pathlib.Path, files: dict[str, str], *, reads_grub_d: bool = True) -> None:
        self.root = tmp_path / "builder-root"
        for path, text in files.items():
            target = self.root / path.lstrip("/")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        self.bin = tmp_path / "grub-bin"
        self.bin.mkdir()
        update = self.bin / "update-grub"
        update.write_text(UPDATE_GRUB.replace("__READ_GRUB_D__", "true" if reads_grub_d else "false"))
        update.chmod(0o755)
        self.log = tmp_path / "grub.log"
        self.log.touch()

    def run(self, block: list[str]) -> subprocess.CompletedProcess[str]:
        named = {path for line in block for path in re.findall(r"(?<![\w$}])/[\w./-]+", line)}
        outside = sorted(p for p in named if not p.startswith(BOOT_CONFIGURATION))
        assert not outside, f"the kernel block names {outside}, outside the image's boot configuration"
        text = "\n".join(block)
        for prefix in ("/etc/default/", "/boot/grub/"):
            text = re.sub(rf"(?<![\w$}}]){re.escape(prefix)}", f"{self.root}{prefix}", text)
        script = self.root.parent / "kernel-block.sh"
        # As the builder runs its step: `sh -e`, so a failing line ends it,
        # and nothing after the block runs.
        script.write_text(text + '\necho "the step goes on"\n')
        env = {"PATH": f"{self.bin}:/usr/bin:/bin", "GRUB_ROOT": str(self.root), "GRUB_LOG": str(self.log)}
        return subprocess.run(
            ["sh", "-e", str(script)], env=env, capture_output=True, text=True, timeout=60, check=False
        )

    def calls(self) -> list[str]:
        return [line.strip() for line in self.log.read_text().splitlines()]

    def files(self) -> dict[str, str]:
        return {str(p.relative_to(self.root)): p.read_text() for p in sorted(self.root.rglob("*")) if p.is_file()}

    def linux_args(self) -> list[str]:
        """The default entry's kernel arguments, after `root=... ro`."""
        [line] = [line for line in (self.root / "boot/grub/grub.cfg").read_text().splitlines() if "\tlinux\t" in line]
        words = line.split()
        return words[words.index("ro") + 1 :]


def _baked_step(world: World, *args: str) -> list[str]:
    """The step of the builder an applied bake created, as the provider
    received it (the fake world's record of the create)."""
    result = world.cli("bake", "--apply", *args)
    assert result.exit_code == 0, result.output
    [created] = world.created()
    assert created["builder"] is True
    return _bake_step(created["user_data"])


@pytest.mark.parametrize(
    "files",
    [
        {"/etc/default/grub": f'GRUB_CMDLINE_LINUX_DEFAULT="{HETZNER_ARGS}"\nGRUB_CMDLINE_LINUX=""\n'},
        {
            "/etc/default/grub": 'GRUB_CMDLINE_LINUX_DEFAULT="quiet splash"\nGRUB_CMDLINE_LINUX=""\n',
            "/etc/default/grub.d/50-cloudimg-settings.cfg": f'GRUB_CMDLINE_LINUX_DEFAULT="{HETZNER_ARGS}"\n',
        },
    ],
    ids=["set-in-default-grub", "set-in-an-earlier-grub-d-file"],
)
def test_a_hetzner_image_boots_with_srso_mitigation_off_after_its_own_arguments(world, tmp_path, files):
    """The Hetzner builder's step appends spec_rstack_overflow=off to the
    default entry's kernel command line, whichever file of the image set
    its own arguments, and keeps them. It runs update-grub once and checks
    the grub.cfg it wrote. It does so before the pre-build and the seal, so
    a grub that fails ends the step before a long build, and a failed step
    is never imaged."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    step = _baked_step(world)
    block = _kernel_block(step)
    assert block, "the Hetzner builder's step runs no update-grub"
    grub = Grub(tmp_path, files)

    done = grub.run(block)

    assert done.returncode == 0, done.stderr
    assert grub.linux_args() == [*HETZNER_ARGS.split(), SRSO_OFF]
    assert grub.calls() == ["update-grub"]
    assert "the step goes on" in done.stdout
    end = step.index(block[-1], step.index(block[0]))
    prebuild = step.index(f'su - sacirunner -c "sh -eu {PREBUILD}"')
    assert end < prebuild < step.index("tailscale logout || true") < step.index("touch /run/cassini-fleet-bake-ok")
    # After the one-time install checks: the image's grub is the base's.
    assert step.index("test -f /var/lib/cassini-fleet-cloud-init-done") < step.index(block[0])


def test_an_aws_image_keeps_its_boot_configuration_untouched(world, tmp_path):
    """AWS's host mitigates SRSO itself, so an AWS builder's step carries no
    kernel argument, writes no grub file, and runs no update-grub, whether
    it holds the kernel block or not. A guard: true before cassini-2i57.20
    too, and kept true by it."""
    world.make(world.pool().replace("[pool]", "[[pool]]") + _aws_pool(world), boot_statuses=AWS_BOOTS_AND_POWERS_OFF)
    step = _baked_step(world, "--pool", "spot")
    grub = Grub(tmp_path, {"/etc/default/grub": 'GRUB_CMDLINE_LINUX_DEFAULT="console=tty1 console=ttyS0"\n'})
    before = grub.files()

    done = grub.run(_kernel_block(step))

    assert done.returncode == 0, done.stderr
    assert "spec_rstack_overflow" not in "\n".join(step)
    assert grub.calls() == []
    assert grub.files() == before
    assert "the step goes on" in done.stdout


def test_a_grub_cfg_without_the_argument_fails_the_step(world, tmp_path):
    """The builder never reboots, so the step's one proof that the image
    boots with the argument is the grub.cfg update-grub wrote. A grub that
    reads no grub.d file writes one without it: the step stops there, so
    the builder never reaches the power-off marker and nothing is imaged."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    block = _kernel_block(_baked_step(world))
    assert block, "the Hetzner builder's step runs no update-grub"
    grub = Grub(tmp_path, {"/etc/default/grub": f'GRUB_CMDLINE_LINUX_DEFAULT="{HETZNER_ARGS}"\n'}, reads_grub_d=False)

    done = grub.run(block)

    assert done.returncode != 0
    assert grub.calls() == ["update-grub"]
    assert SRSO_OFF not in grub.linux_args()
    assert "the step goes on" not in done.stdout


# --- failed images (cassini-9rx5.41) ---------------------------------------------------------


def test_a_failed_image_of_the_pool_is_pruned_with_the_old_ones_and_nothing_else(world):
    """A bake killed while the provider wrote its image leaves it; once the
    provider gives up on it, it is never ready, so it was never counted or
    pruned and billed for ever. It does not count toward --keep."""
    now = _now()
    world.make(
        boot_statuses=BOOTS_AND_POWERS_OFF,
        images=[
            _image("901", now - 5 * HOUR, failed=True),
            _image("902", now - 3 * HOUR),
            _image("903", now - 2 * HOUR),
            _image("904", now - 5 * HOUR, failed=True, pool="other"),
            _image("905", now - 5 * HOUR, failed=True, fleet=None, pool=None),
        ],
    )

    dry = world.json("bake", "--keep", "2")
    assert sorted(dry["would_prune"]) == ["901", "902"]

    payload = world.json("bake", "--apply", "--keep", "2")

    assert payload["error"] is None, payload
    assert sorted([i["id"] for i in payload["pruned"]]) == ["901", "902"]
    assert set(world.images()) == {payload["baked_image"]["id"], "903", "904", "905"}


def test_the_bake_stops_waiting_at_once_when_its_image_fails(world):
    """The provider gave up writing the snapshot: it will never be ready,
    so waiting out the timeout only bills the builder longer. The image
    and the builder are deleted."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, snapshot_ready=False)
    slept = [0]

    def sleep(seconds: float) -> None:
        slept[0] += 1
        state = world.read()
        for raw in state["images"]:
            raw["failed"] = True
        world.path.write_text(json.dumps(state))

    done = bake.bake(
        source=SRC, supervisor=SUPER, apply=True, timeout_s=3600, clock=lambda: 60.0 * slept[0], sleep=sleep
    )

    assert done.error is not None and "gave up" in done.error, done.error
    assert slept[0] < 10
    state = world.read()
    assert state["images"] == [] and state["servers"] == []
    assert done.builder_deleted and done.image is None


# --- the module's reach -------------------------------------------------------------


def test_the_bake_reaches_the_outside_only_through_ports():
    """Like reconcile.py: the provider it is handed or the one the
    command's FleetContext picks (fleet/context.py, cassini-2i57.5), and the
    cloud-init cloudinit.py renders through the context's credential reader,
    never an adapter module or a process of its own. It deletes a builder
    only through the delete gate (fleet/gate.py, cassini-2i57.9)."""
    from tests.test_import_boundaries import PKG, _beyond_the_standard_library, _cassini_targets, _imports

    module = PKG / "fleet" / "bake.py"
    assert not (_beyond_the_standard_library(module) - {"cassini"}), "fleet/bake.py imports a third party"
    assert not {"subprocess", "socket", "urllib", "http"} & _imports(module)
    stray = _cassini_targets(module) - {
        "fleet/__init__.py",
        "fleet/cloudinit.py",
        "fleet/config.py",
        "fleet/context.py",
        "fleet/credentials.py",
        "fleet/domain.py",
        "fleet/gate.py",
        # The builder's ssh alias (cassini-2i57.19): written beside the
        # pool's servers through the ssh file's one writer, from this
        # pool's listing -- a service call, not a port, because the ssh
        # configuration is the fleet's own state, not an outside system.
        "fleet/inventory.py",
        "fleet/service.py",
        # What came of each mutation (cassini-2i57.13), and the stale
        # builder's record reconcile's sweep reports too.
        "fleet/outcome.py",
        "fleet/phases.py",
        "fleet/policy.py",
        "fleet/ports.py",
        "fleet/sweep.py",
        # What it pre-builds is the profile's to say (cassini-2i57.17):
        # profile.for_bake() reads it, input as the configuration is; the
        # repository is read through the context's ports.SourceReader.
        "profile.py",
    }
    assert not stray, f"fleet/bake.py imports {sorted(stray)}"
