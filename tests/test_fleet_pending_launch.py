"""A relaunch attaches before provider listing catches up (cassini-36tr)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cassini import main
from cassini.fleet import launching
from tests import test_fleet_burst
from tests.test_fleet_burst import EXAMPLE, FULL, _plain, _spot_pool

burst = test_fleet_burst.burst


@contextmanager
def _other_launcher(wid, run_id):
    """A real second process holds the kernel lock, including its identity."""
    script = """
import sys
from cassini.fleet import launching
with launching.hold(sys.argv[1], sys.argv[2]) as pending:
    pending.placed('fleet-spot-123')
    print('ready', flush=True)
    sys.stdin.readline()
"""
    with subprocess.Popen(
        [sys.executable, "-c", script, wid, run_id],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(Path(main.__file__).resolve().parent.parent)},
    ) as process:
        try:
            assert process.stdout.readline() == "ready\n"
            yield process
        finally:
            process.communicate("finish\n", timeout=10)
            assert process.returncode == 0


@pytest.mark.parametrize("flags,code", [((), 0), (("--attach-if-running",), 0), (("--fail-if-running",), 1)])
def test_relaunch_attaches_to_pending_run_without_listing_or_creating(burst, tmp_path, flags, code):
    # No server in the provider listing yet. Cloud claim alone cannot help.
    burst.write(EXAMPLE + _spot_pool(), FULL)
    wid = main.worktree_id(str(tmp_path))
    run_id = "a" * 32
    with _other_launcher(wid, run_id):
        result = burst.run(*flags)
        assert result.exit_code == code, result.output
        assert burst.created() == []
        assert burst.seen == {}
        out = _plain(result.output)
        assert run_id in out and "fleet-spot-123" in out
        assert "supervisor has not started yet" in out
        pending = launching.find(run_id[:8])
        assert pending is not None and pending.wid == wid and pending.run_id == run_id


def test_dead_launch_record_never_counts_as_preparation(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    with launching.hold("sa-own", "a" * 32):
        record = launching._directory() / "sa-own.json"
        stale = record.read_text()
    record.write_text(stale)
    assert launching.find("a" * 8) is None
    with launching.hold("sa-own", "b" * 32) as pending:
        assert pending.owned and pending.run_id == "b" * 32


@pytest.mark.parametrize("handoff", [False, True])
@pytest.mark.parametrize("cancelled", [False, True])
def test_preparation_does_not_close_or_interrupt_after_stopping_an_inflight_watcher(
    tmp_path, monkeypatch, handoff, cancelled
):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    entered, release, leave = threading.Event(), threading.Event(), threading.Event()
    joined_or_closed, closed = threading.Event(), threading.Event()
    base_thread = threading.Thread
    watchers, errors, interrupts = [], [], []

    class ObservedThread(base_thread):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if self.name == "cassini-preparation-cancel":
                watchers.append(self)

        def join(self, *args, **kwargs):
            if self.name == "cassini-preparation-cancel":
                # This barrier observes the wait before releasing the real
                # blocked probe; no sleep or scheduling threshold proves it.
                joined_or_closed.set()
            return super().join(*args, **kwargs)

    def blocked_probe(self):
        entered.set()
        assert release.wait(5), "test did not release cancellation probe"
        return cancelled

    def own():
        try:
            with launching.hold("sa-watcher", "request") as pending:
                pending.watch_cancellation()
                pending.watch_cancellation()
                assert leave.wait(5), "test did not let the owner finish"
                if handoff:
                    pending.completed("actual", attached=True)
        except BaseException as error:
            errors.append(error)
        finally:
            closed.set()
            joined_or_closed.set()

    monkeypatch.setattr(launching.threading, "Thread", ObservedThread)
    monkeypatch.setattr(launching.Pending, "cancel_requested", blocked_probe)
    monkeypatch.setattr(launching.launchstamp, "complete", lambda *args: None)
    monkeypatch.setattr(launching.runtime, "interrupt_preparation", lambda: interrupts.append(True))
    owner = base_thread(target=own)
    owner.start()
    try:
        assert entered.wait(5), "watcher did not enter its probe"
        leave.set()
        assert joined_or_closed.wait(5), "owner neither joined nor closed"
        assert not closed.is_set(), "owner closed while its watcher was still using the request context"
        assert len(watchers) == 1, "starting the watcher twice lost ownership of a thread"
    finally:
        leave.set()
        release.set()
        owner.join(5)
        for watcher in watchers:
            base_thread.join(watcher, 5)
    assert not owner.is_alive() and all(not watcher.is_alive() for watcher in watchers)
    assert errors == []
    assert interrupts == [], "an in-flight cancellation interrupted an owner that had already stopped watching"


def test_watcher_start_failure_is_not_masked_by_unstarted_thread_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    start = launching.threading.Thread.start

    def fail_start(self):
        if self.name == "cassini-preparation-cancel":
            raise RuntimeError("could not start cancellation watcher")
        return start(self)

    monkeypatch.setattr(launching.threading.Thread, "start", fail_start)
    with pytest.raises(RuntimeError, match="could not start cancellation watcher"):
        with launching.hold("sa-watcher", "request") as pending:
            pending.watch_cancellation()
    assert launching.find(wid="sa-watcher") is None


def test_preparation_id_precedes_the_first_wait_and_handoff_names_the_same_run(burst, monkeypatch):
    burst.write(EXAMPLE + _spot_pool(), FULL)
    burst.boots()
    launched_ids = []
    launch = main.launch_mod.launch

    def record(*args, **kwargs):
        launched_ids.append(kwargs["run_id"])
        launched = launch(*args, **kwargs)
        launched.run_id = kwargs["run_id"]
        return launched

    monkeypatch.setattr(main.launch_mod, "launch", record)
    result = burst.run()
    assert result.exit_code == 0, result.output
    [run_id] = launched_ids
    out = _plain(result.output)
    assert out.index(f"run {run_id} preparing") < out.index("no machine has room")
    assert f"run {run_id} handed to supervisor on 'fleet-{burst.only_created()}'" in out
    assert f"Cancel preparation: cassini kill {run_id}" in out
    assert f"cancel server: cassini fleet kill {burst.only_created()} --force --no-archive" in out


def test_explicit_cancellation_deletes_a_provisioning_server(burst):
    burst.write(EXAMPLE + _spot_pool(), FULL)
    # The normal launch creates a server, then gives up before it answers.
    result = burst.run("--fleet-wait", "1")
    assert result.exit_code == 2, result.output
    name = burst.only_created()
    result = CliRunner().invoke(main.app, ["fleet", "kill", name, "--force", "--no-archive"])
    assert result.exit_code == 0, result.output
    assert burst.world()["deleted"]


def test_preparation_lock_is_released_before_nodetach_follows_supervisor(burst, tmp_path, monkeypatch):
    burst.write(EXAMPLE + _spot_pool(), FULL)
    burst.boots()
    followed = []

    def follow(*args, **kwargs):
        wid = main.worktree_id(str(tmp_path))
        assert launching.find(wid=wid) is None
        with launching.hold(wid, "successor") as pending:
            assert pending.owned
        followed.append(kwargs["container"])
        return 0

    monkeypatch.setattr(main.follow_mod, "follow_supervisor", follow)
    monkeypatch.setattr(main, "reconcile_and_grade", lambda *a, **k: 0)
    result = burst.run("--nodetach")
    assert result.exit_code == 0, result.output
    assert followed == ["sa-sup"]


@pytest.mark.parametrize(
    "record", [[], {"wid": "other"}, {"wid": "sa-own", "run_id": 9}, {"wid": "sa-own", "run_id": "id", "host": []}]
)
def test_corrupt_pending_record_never_supplies_an_identity(tmp_path, monkeypatch, record):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    with launching.hold("sa-own", "id"):
        (launching._directory() / "sa-own.json").write_text(json.dumps(record))
        assert launching.find("id") is None
        with launching.hold("sa-own", "other") as pending:
            assert not pending.owned and pending.run_id == ""


@pytest.mark.parametrize(
    "change",
    [
        {"wid": "../other"},
        {"run_id": "../id"},
        {"host": []},
        {"host": "-oProxyCommand=bad"},
        {"actual_run_id": []},
        {"actual_run_id": "../other"},
        {"started_at": float("nan")},
        {"started_at": float("inf")},
        {"started_at": True},
        {"exit_code": True},
        {"log_path": []},
        {"phase": "failed"},
    ],
)
def test_invalid_preparation_result_cannot_route_a_request(tmp_path, monkeypatch, change):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    value = launching.PreparationResult("sa-own", "id", "host", "actual", "attached", 0, None, "log", time.time())
    launching._store_result(replace(value, **change))
    assert launching.result("id") is None
