"""Bound the real SDK worker and prove durable fair progress through failures."""

import json
import os
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest

from cassini import runtime
from cassini.fleet import billing_service, transitions
from cassini.fleet.pricing_transport import LocalPricing
from tests.test_fleet_billing_settlement import setup
from tests.test_fleet_costs import resource


def test_failed_old_resource_does_not_starve_later_resources(tmp_path):
    calls = []

    def price(given):
        calls.append(given.server_id)
        raise ValueError("unavailable historical rate")

    ctx, fleet = setup(tmp_path, price)
    resources = [replace(resource(), server_id=f"id-{n}") for n in range(5)]
    ctx.journal.append([transitions.billing_resource_line(r) for r in resources])
    for _ in range(3):
        billing_service.settle(ctx, fleet)
    assert len(calls) == 6
    assert len(set(calls[:5])) == 5
    assert transitions.billing_history(ctx.journal.history()).settlement_cursor is not None


def test_total_budget_stops_after_first_worker_and_cursor_survives(tmp_path, monkeypatch):
    calls = []
    ctx, fleet = setup(tmp_path, lambda _: pytest.fail("must use bounded worker"))
    ctx.journal.append([transitions.billing_resource_line(replace(resource(), server_id=f"id-{n}")) for n in range(4)])

    def price(given, *, timeout_s):
        calls.append((given.server_id, timeout_s))
        raise ValueError("timeout")

    ctx.pricer = SimpleNamespace(price_server=price)
    for _ in range(2):
        moments = iter([0.0, 0.0, 0.0, 11.0])
        monkeypatch.setattr(billing_service, "clock", SimpleNamespace(monotonic=lambda values=moments: next(values)))
        billing_service.settle(ctx, fleet)
    assert [sid for sid, _ in calls] == ["id-0", "id-1"]
    assert all(0 < timeout <= 10 for _, timeout in calls)


def test_real_owned_pricing_child_timeout_leaves_no_child(tmp_path, monkeypatch):
    real_popen = subprocess.Popen
    owned = []

    def spawn(command, **kwargs):
        assert command == [sys.executable, "-m", "cassini.fleet.pricing_worker"]
        assert kwargs["start_new_session"] is True
        assert kwargs["env"] == dict(os.environ)
        process = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
        owned.append(process)
        return process

    monkeypatch.setattr(runtime.subprocess, "Popen", spawn)
    with pytest.raises(runtime.TimeoutExpired):
        runtime.price_fleet_resource("{}", timeout_s=0.1)
    assert owned[0].poll() is not None


def test_replaced_python_environment_reaches_real_child_fake_world(tmp_path, monkeypatch):
    config = tmp_path / "fleet.toml"
    config.write_text(
        '[[pool]]\nname="pool"\nprovider="aws"\nprofile="fixture"\nmarket="spot"\nmax_servers=1\nruns_per_server=1\nserver_types=["type"]\nlocations=["zone"]\nimage="image"\narchive_root="/tmp/archive"\n'
    )
    world = tmp_path / "world.json"
    world.write_text("{}")
    # A Python mapping replacement does not update libc's environment.
    # The explicit Popen env must carry it across this REAL child boundary.
    monkeypatch.setattr(
        os, "environ", {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "CASSINI_FLEET_FAKE": str(world)}
    )
    with pytest.raises(ValueError, match="FakeProvider.*price_server"):
        LocalPricing(config).price_server(resource(), timeout_s=5)


def test_worker_rejects_nonfixed_operation_without_provider_calls():
    done = runtime.price_fleet_resource(json.dumps({"operation": "shell", "argv": ["id"]}), timeout_s=2)
    assert done.returncode == 1
    assert "unsupported fixed pricing operation" in done.stderr
