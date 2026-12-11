"""A preparing run is addressable before it has a supervisor or launch stamp."""

from __future__ import annotations

import json
from contextlib import contextmanager

import pytest
from typer.testing import CliRunner

from cassini import launchstamp, main, model, runtime
from cassini.fleet import launching

WID = "sa-pending"
RUN_ID = "abcdef12000000000000000000000001"


@pytest.fixture
def preparation(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv(runtime.HOST_ENV, raising=False)
    monkeypatch.delenv(runtime.HOST_ORIGIN_ENV, raising=False)
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(main, "worktree_id", lambda root: WID)

    def no_host_read(*args, **kwargs):
        pytest.fail("a preparing run has no supervisor to read; the host preamble must not run")

    monkeypatch.setattr(main, "_per_run", no_host_read)

    @contextmanager
    def hold(*, wid=WID, run_id=RUN_ID, host=None):
        with launching.hold(wid, run_id) as pending:
            if host is not None:
                pending.placed(host)
            yield pending

    return hold


@pytest.mark.parametrize("command", ["status", "fetch"])
@pytest.mark.parametrize("named", [None, WID, RUN_ID, RUN_ID[:8], f"{WID}:{RUN_ID[:8]}"])
@pytest.mark.parametrize("host", [None, "fleet-spot-123"])
def test_pending_run_status_keeps_polling_with_its_real_identity(preparation, command, named, host):
    with preparation(host=host):
        args = [command, "--json", *([named] if named is not None else [])]
        result = CliRunner().invoke(main.app, args)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["state"] == "running"
    assert report["run_id"] == RUN_ID
    assert report["wid"] == WID
    assert report["exit_code"] is None and report["outcome"] is None
    assert "preparing" in report["cause"] and "supervisor has not started" in report["cause"]
    if host:
        assert host in report["cause"]


def test_a_pending_id_works_from_a_different_worktree(preparation, monkeypatch):
    monkeypatch.setattr(main.repo, "repo_root", lambda: pytest.fail("a named pending ID must not resolve the cwd"))
    with preparation():
        result = CliRunner().invoke(main.app, ["status", "--json", RUN_ID])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["wid"] == WID


def test_a_dead_launcher_cannot_keep_a_waiter_running(preparation):
    with preparation():
        record = launching._directory() / f"{WID}.json"
        stale = record.read_text()
    record.write_text(stale)
    assert main._pending_run_report(RUN_ID) is None
    assert main._pending_run_report(None) is None


def test_an_explicit_host_still_overrides_local_preparation(preparation, monkeypatch):
    with preparation(host="fleet-spot-123"):
        monkeypatch.setenv(runtime.HOST_ENV, "operator-chosen")
        assert main._pending_run_report(RUN_ID) is None


def test_handoff_switches_status_to_the_actual_run_even_before_lock_release(preparation):
    with preparation(host="fleet-spot-123"):
        launchstamp.record(WID, "fleet-spot-123", run_id=RUN_ID, full_run=True)
        assert main._pending_run_report(RUN_ID) is None
        assert main._pending_run_report(RUN_ID[:8]) is None
        assert main._pending_run_report(None) is None


def test_pending_and_recorded_runs_cannot_silently_share_a_prefix(preparation):
    recorded = "abcdef12000000000000000000000002"
    launchstamp.record("sa-other", "other-machine", run_id=recorded, full_run=True)
    with preparation():
        result = CliRunner().invoke(main.app, ["status", "--json", RUN_ID[:8]])
    assert result.exit_code == 2, result.output
    assert RUN_ID in result.output and recorded in result.output
    assert result.stdout == ""


def test_two_live_preparations_cannot_silently_share_a_prefix(preparation):
    other = "abcdef12000000000000000000000002"
    with preparation(), preparation(wid="sa-other", run_id=other):
        result = CliRunner().invoke(main.app, ["status", "--json", RUN_ID[:8]])
    assert result.exit_code == 2, result.output
    assert RUN_ID in result.output and other in result.output


def test_old_recorded_run_remains_addressable_while_the_next_one_prepares(preparation):
    recorded = "abcdef12000000000000000000000002"
    launchstamp.record(WID, "old-machine", run_id=recorded, full_run=True)
    with preparation():
        assert main._pending_run_report(recorded) is None
        assert main._pending_run_report(f"{WID}:{recorded}") is None
        assert main._pending_run_report(None).run_id == RUN_ID


def test_pending_status_uses_the_existing_closed_state_vocabulary(preparation):
    with preparation():
        report = main._pending_run_report(RUN_ID)
    assert report.state in main.ReconcileState
    assert report.state is main.ReconcileState.RUNNING
    assert str(model.RunKey(report.wid, report.run_id)) == f"{WID}:{RUN_ID}"
