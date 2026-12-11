"""A detached request keeps its identity through failure or attachment elsewhere."""

from __future__ import annotations

import json
import os
import time

import pytest
from typer.testing import CliRunner

from cassini import launchstamp, main, runtime
from cassini.fleet import launching

WID = "sa-preparation"
REQUEST = "abcdef12000000000000000000000001"
ACTUAL = "12345678000000000000000000000001"


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv(runtime.HOST_ENV, raising=False)
    monkeypatch.delenv(runtime.HOST_ORIGIN_ENV, raising=False)
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(main, "worktree_id", lambda root: WID)
    monkeypatch.setattr(main.fleet_service, "configured", lambda: True)
    monkeypatch.setattr(main.daemon, "observer", lambda: object())

    def store(*, phase="failed", started_at=None, run_id=REQUEST, actual_run_id=None):
        value = launching.PreparationResult(
            WID,
            run_id,
            "fleet-spot-123",
            actual_run_id,
            phase,
            2 if phase == "failed" else 0,
            "preparation failed before supervisor handoff; see preparation.log" if phase == "failed" else None,
            "preparation.log",
            time.time() if started_at is None else started_at,
        )
        launching._store_result(value)
        return value

    return store


@pytest.mark.parametrize("command", ["status", "fetch"])
@pytest.mark.parametrize("named", [None, WID, REQUEST, REQUEST[:8], f"{WID}:{REQUEST[:8]}"])
def test_failed_preparation_is_terminal_and_never_asks_an_unstarted_supervisor(prepared, monkeypatch, command, named):
    prepared()
    monkeypatch.setattr(main, "_per_run", lambda *a: pytest.fail("a failed preparation has no supervisor to poll"))
    answer = CliRunner().invoke(main.app, [command, "--json", *([named] if named else [])])
    assert answer.exit_code == 2, (answer.output, answer.exception)
    report = json.loads(answer.stdout)
    assert report["state"] == "finished" and report["outcome"] == "provisioning_failed"
    assert report["run_id"] == REQUEST and report["exit_code"] == 2
    assert "preparation failed" in report["cause"] and "preparation.log" in report["cause"]


def test_new_preparation_outranks_an_older_failed_request_for_current_worktree(prepared):
    prepared()
    with launching.hold(WID, ACTUAL):
        answer = CliRunner().invoke(main.app, ["status", "--json"])
    assert answer.exit_code == 0, answer.output
    assert json.loads(answer.stdout)["run_id"] == ACTUAL
    assert json.loads(answer.stdout)["state"] == "running"


def test_a_later_launch_is_not_shadowed_by_old_preparation_failure(prepared):
    prepared(started_at=1)
    launchstamp.record(WID, "new-host", run_id=ACTUAL, full_run=True)
    assert main._preparation_failure_report(None) is None
    assert main._preparation_failure_report(REQUEST).run_id == REQUEST


def test_a_successful_handoff_is_authority_over_a_later_local_error(prepared):
    prepared()
    launchstamp.record(WID, "accepted-host", run_id=REQUEST, full_run=True)
    assert main._preparation_failure_report(REQUEST) is None


@pytest.mark.parametrize("named", [None, WID, REQUEST, REQUEST[:8], f"{WID}:{REQUEST[:8]}"])
def test_attachment_request_routes_to_actual_supervisor_even_without_its_launch_stamp(prepared, named):
    prepared(phase="attached", actual_run_id=ACTUAL)
    per_run = main._per_run(named)
    assert per_run.wid == WID
    assert per_run.id_ == f"{WID}:{ACTUAL}"
    assert per_run.host.alias == "fleet-spot-123" and per_run.run_id == ACTUAL


def test_an_explicit_host_wins_over_the_attachment_host(prepared, monkeypatch):
    prepared(phase="attached", actual_run_id=ACTUAL)
    monkeypatch.setenv(runtime.HOST_ENV, "operator-chosen")
    per_run = main._per_run(REQUEST)
    assert per_run.host.alias == "operator-chosen"
    assert per_run.id_ == f"{WID}:{ACTUAL}"


def test_a_prefix_shared_by_a_preparation_and_an_unrelated_launch_is_refused(prepared):
    prepared(phase="attached", actual_run_id=ACTUAL)
    other = REQUEST[:-1] + "2"
    launchstamp.record("sa-other", "other-host", run_id=other, full_run=True)
    answer = CliRunner().invoke(main.app, ["status", "--json", REQUEST[:8]])
    assert answer.exit_code == 2, answer.output
    assert REQUEST in answer.output and other in answer.output
    assert answer.stdout == ""
