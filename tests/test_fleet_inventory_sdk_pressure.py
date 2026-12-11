"""Production composition, official SDK and real local HTTP request accounting."""

from __future__ import annotations

import pytest

from cassini.fleet import context
from cassini.fleet.domain import EPHEMERAL_SELECTOR, ServerRequest
from cassini.fleet.ports import ProviderRateLimited
from tests import test_fleet_hetzner as hetzner_http
from tests.fleet_world import condemned, pool

api = hetzner_http.api
FLEET_LABELS = hetzner_http.FLEET_LABELS
_error = hetzner_http._error


def _context(tmp_path, monkeypatch, **pool_options):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    path = tmp_path / "fleet.toml"
    path.write_text(pool(**pool_options))
    return context.build(path)


def test_production_context_coalesces_twelve_metadata_reads_but_fresh_safety_reads_bypass_it(
    tmp_path, monkeypatch, api
):
    api.add_server("burst-1", FLEET_LABELS)
    ctx = _context(tmp_path, monkeypatch)
    selected = ctx.config.pools[0]
    for _ in range(12):
        assert ctx.inventory_cache.read(selected)[0].name == "burst-1"
    assert len(api.calls("GET", "/servers")) == 1
    assert ctx.providers(selected).list_servers(EPHEMERAL_SELECTOR)
    assert ctx.providers(selected).list_servers(EPHEMERAL_SELECTOR)
    assert len(api.calls("GET", "/servers")) == 3


def test_successful_label_create_and_delete_invalidate_the_actual_composed_cache(tmp_path, monkeypatch, api):
    raw = api.add_server("burst-1", FLEET_LABELS)
    ctx = _context(tmp_path, monkeypatch)
    selected = ctx.config.pools[0]
    assert ctx.inventory_cache.read(selected)[0].labels == FLEET_LABELS
    provider = ctx.providers(selected)
    provider.set_labels(str(raw["id"]), {**FLEET_LABELS, "cassini.seen-at": "1796800000"})
    assert ctx.inventory_cache.read(selected)[0].labels["cassini.seen-at"] == "1796800000"
    created = provider.create_server(
        ServerRequest("burst-2", ("ccx63",), ("hel1",), "ubuntu-24.04", labels=FLEET_LABELS)
    )
    assert {server.name for server in ctx.inventory_cache.read(selected)} == {"burst-1", "burst-2"}
    provider.delete_server(condemned(created.id, created=created.created_at, name=created.name))
    assert [server.name for server in ctx.inventory_cache.read(selected)] == ["burst-1"]


def test_same_token_in_two_pools_shares_cooldown_for_every_sdk_operation(tmp_path, monkeypatch, api):
    api.add_server("burst-1", FLEET_LABELS)
    ctx = _context(tmp_path, monkeypatch)
    selected = ctx.config.pools[0]
    original = api.handle

    def limit(method, path, query, body):
        return 429, _error("rate_limit_exceeded", "SECRET-TOKEN-PREFIX should never escape")

    api.handle = limit
    # The unmodified official SDK retries five times, six actual HTTP attempts.
    with pytest.raises(ProviderRateLimited) as error:
        ctx.providers(selected).list_servers(EPHEMERAL_SELECTOR)
    assert "SECRET-TOKEN-PREFIX" not in str(error.value)
    assert len(api.requests) == 6
    api.handle = original
    from dataclasses import replace

    other = replace(selected, name="another-pool")
    provider = ctx.providers(other)
    operations = [
        lambda: provider.list_servers(EPHEMERAL_SELECTOR),
        lambda: provider.read_server("123"),
        lambda: provider.set_labels("123", FLEET_LABELS),
        lambda: provider.delete_server(condemned("123")),
        lambda: provider.create_server(
            ServerRequest("another-pool-2", ("ccx63",), ("hel1",), "ubuntu-24.04", labels={})
        ),
        lambda: provider.create_builder(ServerRequest("builder", ("ccx63",), ("hel1",), "ubuntu-24.04", labels={})),
        lambda: provider.list_images("cassini.fleet=image"),
        lambda: provider.delete_image("123"),
        lambda: provider.snapshot_server("123", "snapshot", {}),
        lambda: provider.price_server(None),
    ]
    for operation in operations:
        with pytest.raises(ProviderRateLimited):
            operation()
    assert len(api.requests) == 6
    assert not any(b"SECRET-TOKEN-PREFIX" in path.read_bytes() for path in (tmp_path / "cache").rglob("*.sqlite3"))


def test_token_file_rotation_and_endpoint_change_do_not_reuse_another_account(tmp_path, monkeypatch, api):
    api.add_server("burst-1", FLEET_LABELS)
    token = tmp_path / "token"
    token.write_text("first-private-token")
    ctx = _context(tmp_path, monkeypatch, token_file=str(token))
    selected = ctx.config.pools[0]
    assert ctx.inventory_cache.read(selected)
    assert len(api.requests) == 1
    token.write_text("second-private-token")
    next_ctx = context.build(tmp_path / "fleet.toml")
    assert next_ctx.inventory_cache.read(next_ctx.config.pools[0])
    assert len(api.requests) == 2
    before = next_ctx.inventory_cache.scope_for(next_ctx.config.pools[0])
    monkeypatch.setenv("HCLOUD_ENDPOINT", "http://different.invalid/v1")
    assert context._listing_scope(next_ctx.config, selected, next_ctx.credentials) != before


def test_twelve_independent_launchers_make_one_actual_sdk_http_listing(tmp_path, monkeypatch, api):
    import os
    import subprocess
    import sys

    api.add_server("burst-1", FLEET_LABELS)
    ctx = _context(tmp_path, monkeypatch)
    script = """
import sys
from pathlib import Path
from cassini.fleet.context import build
ctx=build(Path(sys.argv[1]))
assert [s.name for s in ctx.inventory_cache.read(ctx.config.pools[0])]==["burst-1"]
"""
    children = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(ctx.config.path)],
            env=dict(os.environ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(12)
    ]
    try:
        for child in children:
            out, err = child.communicate(timeout=30)
            assert child.returncode == 0, (out, err)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait()
    assert len(api.requests) == 1
    assert api.requests[0]["path"] == "/servers"


def test_two_already_inflight_sdk_calls_finish_their_bounded_retries_then_share_the_refusal(tmp_path, monkeypatch, api):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    ctx = _context(tmp_path, monkeypatch)
    selected = ctx.config.pools[0]
    barrier = threading.Barrier(2)
    seen = set()
    lock = threading.Lock()

    def limit(method, path, query, body):
        selector = query.get("label_selector", [""])[0]
        with lock:
            first = selector not in seen
            seen.add(selector)
        if first:
            barrier.wait(timeout=10)
        return 429, _error("rate_limit_exceeded", "SECRET-TOKEN-PREFIX should never escape")

    api.handle = limit

    def list_one(selector):
        with pytest.raises(ProviderRateLimited):
            ctx.providers(selected).list_servers(selector)

    with ThreadPoolExecutor(2) as workers:
        futures = [workers.submit(list_one, selector) for selector in ("one", "two")]
        for future in futures:
            future.result(timeout=90)
    assert len(api.requests) == 12  # Six SDK attempts per operation already in flight.
    list_one("three")
    assert len(api.requests) == 12


def test_cache_precondition_failure_prevents_any_actual_sdk_request(tmp_path, monkeypatch, api):
    ctx = _context(tmp_path, monkeypatch)

    def fail(_):
        raise OSError("cache invalidation failed before mutation")

    monkeypatch.setattr(ctx.inventory_cache.store, "invalidate", fail)
    request = ServerRequest("burst-2", ("ccx63",), ("hel1",), "ubuntu-24.04", labels=FLEET_LABELS)
    with pytest.raises(OSError, match="before mutation"):
        ctx.providers(ctx.config.pools[0]).create_server(request)
    assert api.requests == []


def test_acknowledged_sdk_creation_has_no_fallible_post_success_cache_hook(tmp_path, monkeypatch, api):
    ctx = _context(tmp_path, monkeypatch)
    original = ctx.inventory_cache.store.invalidate
    invalidations = []

    def only_precondition(key):
        invalidations.append(key)
        if len(invalidations) > 1:
            raise OSError("a post-success cache write would hide a real server")
        original(key)

    monkeypatch.setattr(ctx.inventory_cache.store, "invalidate", only_precondition)
    request = ServerRequest("burst-2", ("ccx63",), ("hel1",), "ubuntu-24.04", labels=FLEET_LABELS)
    created = ctx.providers(ctx.config.pools[0]).create_server(request)
    assert created.id == str(next(iter(api.servers)))
    assert len(invalidations) == 1
    assert [server.id for server in ctx.inventory_cache.read(ctx.config.pools[0])] == [created.id]
