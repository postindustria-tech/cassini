"""A positive executed count cannot turn a signal kill into a completed run."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from dataclasses import replace

import pytest
from textual.widgets import DataTable

from cassini import labels, main, manifest, model, stats_app, top
from cassini.stats_app import StatsApp
from tests import capabilities
from tests.test_a_finished_run_says_how_it_ended import _cell, _json_row, _record, _run, _supervisor
from tests.test_a_killed_run_names_the_signal import (
    TestAKillAfterTheSuitesPassedIsNamedToo as _PassedSuites,
)
from tests.test_a_killed_run_names_the_signal import (
    _finished_run,
    _local_run_remote,
)
from tests.test_stats_app import _stats, run_settled


@pytest.mark.parametrize(
    "code,name",
    [(-9, "SIGKILL"), (137, "SIGKILL"), (247, "SIGKILL"), (-15, "SIGTERM"), (143, "SIGTERM"), (241, "SIGTERM")],
)
@pytest.mark.parametrize("executed", [42, 0, None])
def test_signal_ending_keeps_the_exit_and_any_executed_count(tmp_path, code, name, executed):
    run = _run(_supervisor(exit_code=code, record=_record(tmp_path, exit_code=code, executed=executed)))
    assert run.ended.value == "killed"
    assert run.exit_code == code
    assert run.executed == executed
    cell = _cell(run)
    assert "killed" in cell and name in cell
    assert "finished" not in cell and "OOM" not in cell and "reclaim" not in cell.lower()
    assert f"exit {code}" in cell
    if executed is not None:
        assert f"{executed} tests ran" in cell
    assert top._exit_cell(run).plain == f"{code} · killed"
    row = _json_row(run)
    assert row["ended"] == "killed" and row["executed"] == executed


def test_a_signal_can_be_named_without_a_manifest():
    run = _run(_supervisor(exit_code=137, read=False))
    assert run.ended.value == "killed"
    assert "SIGKILL" in _cell(run)
    assert "tests ran" not in _cell(run)


def test_a_recorded_provisioning_error_keeps_precedence(tmp_path):
    run = _run(
        _supervisor(
            exit_code=137,
            record=_record(tmp_path, exit_code=137, executed=42, provisioning_error="compose refused startup"),
        )
    )
    assert run.ended is model.Ended.BROKE
    assert "provisioning error recorded" in _cell(run)


@pytest.mark.parametrize("code", [0, 1, 2, 100, 129, 139, 134])
def test_ordinary_or_unnamed_exits_do_not_become_kills(tmp_path, code):
    run = _run(_supervisor(exit_code=code, record=_record(tmp_path, exit_code=code, executed=42)))
    assert run.ended is model.Ended.TESTS_RAN
    assert "killed" not in _cell(run)


@pytest.mark.parametrize("failed", [0, 2])
@pytest.mark.parametrize("with_reports", [False, True])
@pytest.mark.parametrize("kind", [labels.Kind.RUN, labels.Kind.TEST])
def test_status_names_a_post_test_kill_without_using_it_as_a_test_verdict(
    tmp_path, monkeypatch, capsys, failed, with_reports, kind
):
    dest = _PassedSuites()._seed(tmp_path, monkeypatch, exit_code=137)
    stamp = dest / "test-results" / "innet_080926_1000"
    (stamp / "unit.json").write_text(json.dumps({"summary": {"total": 42, "passed": 42 - failed, "failed": failed}}))
    record = manifest.read_verified(str(dest), "run-K")
    manifest.write(
        str(dest),
        replace(
            record,
            kind=kind.value,
            results_dirs=record.results_dirs if with_reports else (),
            failure_excerpt="last words retained before the kill",
        ),
    )
    monkeypatch.setattr(main.runtime, "_run_remote", _local_run_remote)
    monkeypatch.setattr(main.runtime, "on_workload_host", lambda: True)
    report = main.reconcile(
        capabilities.observer(),
        "sa-oom",
        str(dest),
        started=None,
        run=_finished_run(run_id="run-K", wid="sa-oom", exit_code=137),
    )
    err = capsys.readouterr().err
    assert "SIGKILL" in err and "128+9" in err
    assert report.outcome is main.Outcome.INDETERMINATE
    assert report.exit_code == 137 and "SIGKILL" in report.cause
    assert "last words retained before the kill" in report.cause


@pytest.mark.asyncio
async def test_stats_tui_displays_the_same_killed_ending(tmp_path, monkeypatch):
    run = _run(_supervisor(exit_code=247, record=_record(tmp_path, exit_code=247, executed=42)))
    snapshot = _stats(runs={"killed-run": run})
    monkeypatch.setattr(stats_app, "box_stats", lambda observer: snapshot)
    app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator(), show_all=True)
    async with run_settled(app):
        app._render(snapshot)
        table = app.query_one("#runs", DataTable)
        state = table.get_cell("STATE", "killed-run")
        assert "killed" in state.plain and "SIGKILL" in state.plain
        assert "42 tests ran" in state.plain and "finished" not in state.plain


@pytest.mark.parametrize("encoding", ["direct", "shell", "sys_exit"])
def test_real_process_kill_encodings_reach_the_same_display(tmp_path, encoding):
    child = "import os, signal; print('tests executed', flush=True); os.kill(os.getpid(), signal.SIGKILL)"
    if encoding == "direct":
        argv = [sys.executable, "-c", child]
        expected = -signal.SIGKILL
    elif encoding == "shell":
        argv = ["bash", "-c", '"$1" -c "$2"; code=$?; exit "$code"', "bash", sys.executable, child]
        expected = 137
    else:
        wrapper = "import subprocess, sys; sys.exit(subprocess.run([sys.executable, '-c', sys.argv[1]]).returncode)"
        argv = [sys.executable, "-c", wrapper, child]
        expected = 247
    result = subprocess.run(argv, capture_output=True, text=True, check=False)
    assert result.stdout == "tests executed\n" and result.returncode == expected
    run = _run(
        _supervisor(exit_code=result.returncode, record=_record(tmp_path, exit_code=result.returncode, executed=1))
    )
    assert run.ended.value == "killed"
    assert "SIGKILL" in _cell(run) and "1 tests ran" in _cell(run)
