"""A broken observer or blocked main reconciler cannot grant an endless lease."""

from __future__ import annotations

import fcntl
import json
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from cassini.fleet import context, fake, gate, policy, reaping, reconcile
from cassini.fleet.domain import SEEN_AT_LABEL, FleetValue, Selector
from tests.fleet_world import BUSY, IDLE, WITNESS, server, top_once


def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def old(world, *, machines=None, seen=None, **extra):
    when = now()
    world.make(machines=machines, servers=[server("101", "burst-1", created=when - timedelta(hours=2))], **extra)
    if seen is not None:
        ctx, pool, _, record = provider_record(world)
        with ctx.control_observations.hold(pool, record) as observation:
            observation.renew(seen)
    return when


def provider_record(world):
    ctx = context.build(provider_only=True)
    pool = ctx.config.pools[0]
    provider = ctx.providers(pool)
    record = provider.list_servers(Selector.of(FleetValue.EPHEMERAL, pool.name))[0]
    return ctx, pool, provider, record


def gate_expiry(record, pool, provider, clock):
    return gate.control_expiry(
        record, pool, provider, clock, control_observations=context.build(provider_only=True).control_observations
    )


def test_provider_only_reaping_needs_no_docker_ssh_archive_or_probe(world, monkeypatch, tmp_path):
    old(
        world,
        machines={"fleet-burst-1": {"top_once": top_once(error="unreachable")}},
        images=[{"id": "stuck", "status": "creating", "created_at": "2020-01-01T00:00:00Z"}],
    )

    def forbidden(*args, **kwargs):
        pytest.fail("the expiry path reached a workload capability")

    monkeypatch.setattr(fake, "FakeProbe", forbidden)
    monkeypatch.setattr(fake, "FakeArchiver", forbidden)
    monkeypatch.setattr(fake, "FakeFence", forbidden)
    monkeypatch.setattr(context, "_reachable", forbidden)
    monkeypatch.setenv("PATH", str(tmp_path / "no-executables"))
    result = world.cli("reap", "--apply", "--json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert world.deleted() == ["101"]
    assert report["decisions"][0]["outcome"]["code"] == "done"
    assert "unverified" in report["decisions"][0]["preservation"]
    assert world.read()["images"][0]["id"] == "stuck"
    assert not world.ssh_file.exists()
    assert len(world.journal()) == 2
    assert not list(world.tmp.rglob(".ingested"))


def test_dry_run_changes_neither_provider_nor_journal(world):
    old(world)
    before = world.path.read_bytes()
    result = world.cli("reap", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["decisions"][0]["verdict"]["action"] == "delete"
    assert world.path.read_bytes() == before
    assert not world.journal_file.exists()


def test_fresh_controller_lease_preserves_worker_even_with_recent_client_activity(world):
    moment = now()
    old(world, seen=moment - timedelta(minutes=45))
    result = reaping.reap(apply=True, now=moment)
    assert not result.failed and not world.deleted()
    assert result.decisions[0].verdict.due_at == moment + timedelta(minutes=15)


def test_a_recent_shared_seen_at_is_not_a_controller_lease(world):
    moment = old(world)
    servers = list(world.servers().values())
    servers[0]["labels"][SEEN_AT_LABEL] = policy.stamp_label(moment)
    world.update(servers=servers)
    reaping.reap(apply=True, now=moment)
    assert world.deleted() == ["101"]


def test_fresh_provider_lease_cancels_stale_expiry_plan(world):
    moment = old(world)
    _, pool, provider, planned = provider_record(world)
    with context.build(provider_only=True).control_observations.hold(pool, planned) as observation:
        observation.renew(moment)
    result = gate_expiry(planned, pool, provider, lambda: moment)
    assert isinstance(result, gate.Kept)
    assert result.verdict.action is policy.Action.KEEP
    assert not world.deleted()


def test_relabelled_resource_is_not_deleted_from_old_plan(world):
    moment = old(world)
    _, pool, provider, planned = provider_record(world)
    provider.set_labels(planned.id, {**planned.labels, "cassini.pool": "another-pool"})
    result = gate_expiry(planned, pool, provider, lambda: moment)
    assert isinstance(result, gate.Kept)
    assert not world.deleted()


def test_reused_provider_identity_is_not_deleted(world):
    moment = old(world)
    _, pool, provider, planned = provider_record(world)
    servers = list(world.servers().values())
    servers[0]["created_at"] = moment.isoformat()
    world.update(servers=servers)
    assert isinstance(gate_expiry(planned, pool, provider, lambda: moment), gate.Kept)
    assert not world.deleted()


def test_expiry_skips_busy_publication_then_retries(world):
    moment = old(world)
    _, pool, provider, record = provider_record(world)
    with context.build(provider_only=True).control_observations.hold(pool, record):
        result = gate_expiry(record, pool, provider, lambda: moment)
        assert isinstance(result, gate.Kept)
        assert result.reason == "control-busy"
        assert not world.deleted()
    assert isinstance(gate_expiry(record, pool, provider, lambda: moment), gate.Deleted)
    assert world.deleted() == ["101"]


def test_expiry_runs_in_another_process_while_main_reconcile_lock_is_held(world):
    old(world)
    ctx = context.build(provider_only=True)
    with ctx.journal.reconciling():
        lock = world.tmp / "fleet-reconcile.lock"
        with lock.open("w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            result = subprocess.run(
                [sys.executable, "-m", "cassini.main", "fleet", "reap", "--apply", "--json"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, (result.stdout, result.stderr)
            assert world.deleted() == ["101"]


def test_configured_permanent_name_is_never_reaped_even_if_mislabelled(world):
    moment = now()
    world.make(
        config=WITNESS + world.pool(), servers=[server("101", "worker-a-vm", created=moment - timedelta(days=1))]
    )
    done = reaping.reap(apply=True, now=moment)
    assert done.decisions[0].verdict.rule is policy.Rule.PERMANENT
    assert not world.deleted()


def test_provider_list_failure_is_visible_not_a_fabricated_deletion(world):
    old(world, list_errors={"burst": "API unavailable"})
    result = world.cli("reap", "--apply", "--json")
    assert result.exit_code == 1
    assert json.loads(result.stdout)["errors"]
    assert not world.deleted()


def test_provider_delete_failure_is_reported_and_retryable(world, monkeypatch):
    moment = old(world)
    ctx, _, provider, _ = provider_record(world)

    def failed(*args):
        raise OSError("provider did not accept deletion")

    monkeypatch.setattr(provider, "delete_server", failed)
    ctx = replace(ctx, providers=lambda pool: provider)
    done = reaping.reap(apply=True, context=ctx, now=moment)
    assert done.failed and done.decisions[0].outcome.code.value == "failed"
    assert not world.deleted()
    assert world.journal()[-1]["outcome"] == "failed"


@pytest.mark.parametrize(
    "reading",
    [
        {"top_once": top_once(error="not reachable")},
        {"top_once": top_once(poll_complete="no")},
        {"raise": "controller probe failed"},
    ],
)
def test_failed_or_partial_observation_never_renews_controller_lease(world, reading):
    moment = old(world, machines={"fleet-burst-1": reading})
    reconcile.reconcile(apply=True, now=moment)
    ctx, pool, _, record = provider_record(world)
    assert ctx.control_observations.read(pool, record) is None


def test_complete_applying_controller_observation_renews_before_ingestion(world, monkeypatch):
    moment = old(world, machines={"fleet-burst-1": BUSY})
    original = reconcile._ingest_completed

    def ingest(fleet):
        ctx, pool, _, record = provider_record(world)
        assert ctx.control_observations.read(pool, record) == policy.stamp_label(moment)
        return original(fleet)

    monkeypatch.setattr(reconcile, "_ingest_completed", ingest)
    done = reconcile.reconcile(apply=True, now=moment)
    assert not done.controller_observation_errors
    assert not world.deleted()
    reaping.reap(apply=True, now=moment)
    assert not world.deleted()


def test_status_reader_does_not_renew_a_controller_lease(world):
    old(world, machines={"fleet-burst-1": IDLE})
    result = world.cli("status", "--json")
    assert result.exit_code == 0, result.output
    ctx, pool, _, record = provider_record(world)
    assert ctx.control_observations.read(pool, record) is None


def test_renewal_excludes_another_process_and_survives_its_restart(world):
    moment = old(world)
    ctx, pool, provider, record = provider_record(world)
    command = [sys.executable, "-m", "cassini.main", "fleet", "reap", "--apply", "--json"]
    with ctx.control_observations.hold(pool, record) as observation:
        first = subprocess.run(command, capture_output=True, text=True, timeout=30)
        assert first.returncode == 0, (first.stdout, first.stderr)
        assert json.loads(first.stdout)["decisions"][0]["outcome"]["reason"] == "control-busy"
        assert not world.deleted()
        observation.renew(moment)
    # A new CLI process sees the durable renewal, rather than a local cache.
    second = subprocess.run(command, capture_output=True, text=True, timeout=30)
    assert second.returncode == 0, (second.stdout, second.stderr)
    assert json.loads(second.stdout)["decisions"][0]["verdict"]["action"] == "keep"
    assert not world.deleted()


def test_busy_main_audit_log_cannot_block_expiry_but_is_reported(world):
    old(world)
    world.journal_file.parent.mkdir(parents=True, exist_ok=True)
    with world.journal_file.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        done = subprocess.run(
            [sys.executable, "-m", "cassini.main", "fleet", "reap", "--apply", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert done.returncode == 1, (done.stdout, done.stderr)
        assert world.deleted() == ["101"]
        assert len(json.loads(done.stdout)["journal_errors"]) == 2
        assert world.journal_file.read_bytes() == b""


def test_stale_client_full_map_label_write_cannot_erase_controller_observation(world):
    moment = old(world, machines={"fleet-burst-1": BUSY})
    ctx, pool, provider, record = provider_record(world)
    stale = provider.list_servers(Selector.of(FleetValue.EPHEMERAL, pool.name))
    reconcile.reconcile(apply=True, now=moment)
    # The client listed metadata before the controller published its clock.
    reconcile._write_stamps(provider, record, pool, {SEEN_AT_LABEL: policy.stamp_label(moment)}, moment, listed=stale)
    assert ctx.control_observations.read(pool, record) == policy.stamp_label(moment)
    assert isinstance(gate_expiry(record, pool, provider, lambda: moment), gate.Kept)
    assert not world.deleted()


def test_old_complete_observation_cannot_renew_changed_provider_identity(world):
    from cassini.fleet import inventory

    moment = old(world, machines={"fleet-burst-1": BUSY})
    ctx = context.build()
    fleet = inventory.status(ctx, now=moment)
    _, pool, provider, original = provider_record(world)
    records = list(world.servers().values())
    records[0]["created_at"] = moment.isoformat()
    world.update(servers=records)
    changed = provider.list_servers(Selector.of(FleetValue.EPHEMERAL, pool.name))[0]
    errors = reconcile._renew_control_observations(fleet, ctx.providers, ctx.control_observations)
    assert "burst-1" in errors
    assert ctx.control_observations.read(pool, original) is None
    assert ctx.control_observations.read(pool, changed) is None


def test_remote_controller_client_cannot_reap_using_its_empty_local_store(world):
    old(world, config='controller_host = "cassini-controller"\n' + world.pool())
    result = world.cli("reap", "--apply", "--json")
    assert result.exit_code == 2, result.output
    assert "must run on the controller" in json.loads(result.stdout)["refusal"]
    assert not world.deleted()


def test_client_applying_reconciliation_does_not_publish_controller_observations(world):
    moment = old(
        world, machines={"fleet-burst-1": BUSY}, config='controller_host = "cassini-controller"\n' + world.pool()
    )
    reconcile.reconcile(apply=True, now=moment)
    ctx, pool, _, record = provider_record(world)
    assert ctx.control_observations.read(pool, record) is None


def test_controller_record_is_private_and_bound_to_instance_identity(world):
    moment = old(world)
    ctx, pool, _, record = provider_record(world)
    with ctx.control_observations.hold(pool, record) as observation:
        observation.renew(moment)
    files = list((world.state / "cassini/controller-observations").glob("*.json"))
    assert len(files) == 1 and files[0].stat().st_mode & 0o777 == 0o600
    # A misplaced record cannot grant a different instance another lifetime.
    data = json.loads(files[0].read_text())
    data["identity"]["id"] = "other"
    files[0].write_text(json.dumps(data))
    assert ctx.control_observations.read(pool, record) is None
    assert isinstance(gate_expiry(record, pool, ctx.providers(pool), lambda: moment), gate.Deleted)


def test_controller_environment_override_also_refuses_client_reaping(world, monkeypatch):
    old(world)
    monkeypatch.setenv("CASSINI_FLEET_CONTROLLER", "cassini-controller")
    result = world.cli("reap", "--apply", "--json")
    assert result.exit_code == 2, result.output
    assert "must run on the controller" in json.loads(result.stdout)["refusal"]
    assert not world.deleted()
