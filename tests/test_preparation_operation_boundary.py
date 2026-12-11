"""Preparation is a fixed Cassini request, never a generic process launcher."""

import inspect
import os
import stat
import sys
from dataclasses import fields
from types import SimpleNamespace

import pytest

from cassini import runtime


@pytest.mark.parametrize(
    "argv",
    [["bash", "-c", "docker ps"], ["ssh", "box", "docker ps"], ["python3", "-c", "print('caller code')"]],
)
def test_preparation_refuses_the_old_generic_process_api(argv, tmp_path, monkeypatch):
    spawned = []
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **k: spawned.append((a, k)) or SimpleNamespace(pid=123))
    with pytest.raises(TypeError):
        runtime.start_preparation(argv, env={}, lock_fd=0, log_path=str(tmp_path / "worker.log"))
    assert spawned == []
    assert not (tmp_path / "worker.log").exists()


def test_preparation_api_has_only_request_and_ownership_data():
    assert list(inspect.signature(runtime.start_preparation).parameters) == ["request", "lock_fd", "log_path"]


@pytest.mark.parametrize("value", [["bash", "-c", "docker ps"], {"script": "docker ps"}, "docker ps"])
def test_only_a_preparation_request_can_reach_process_creation(value, tmp_path, monkeypatch):
    monkeypatch.setattr(
        runtime.subprocess, "Popen", lambda *a, **k: pytest.fail("raw command reached process creation")
    )
    with pytest.raises(TypeError, match="PreparationRequest"):
        runtime.start_preparation(value, lock_fd=0, log_path=str(tmp_path / "worker.log"))
    assert not (tmp_path / "worker.log").exists()


def test_preparation_request_schema_cannot_choose_code_or_process_environment():
    assert [field.name for field in fields(runtime.PreparationRequest)] == [
        "wid",
        "run_id",
        "run_arguments",
        "fleet_wait_s",
    ]
    for key in ("argv", "executable", "script", "env"):
        with pytest.raises(TypeError):
            runtime.PreparationRequest("sa-request", "request-id", (), 7, **{key: "docker ps"})


@pytest.mark.parametrize("wait", [-1, 0.5, float("nan"), float("inf"), True, "7"])
def test_invalid_wait_cannot_be_interpreted_as_worker_options(wait):
    with pytest.raises(ValueError, match="whole nonnegative"):
        runtime.PreparationRequest("sa-request", "request-id", (), wait)


@pytest.mark.parametrize("arguments", [["--anything"], ("with\0nul",), (42,)])
def test_preparation_arguments_must_be_literal_string_data(arguments):
    with pytest.raises(TypeError, match="literal strings"):
        runtime.PreparationRequest("sa-request", "request-id", arguments, 7)


def test_runtime_owns_the_executable_source_run_command_and_worker_markers(tmp_path, monkeypatch):
    spawned = []
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **k: spawned.append((a, k)) or SimpleNamespace(pid=123))
    monkeypatch.setenv("PREPARATION_LITERAL_DATA", "$(touch caller-code); docker ps")
    monkeypatch.setenv(runtime.PREPARATION_ID_ENV, "stale-request")
    arguments = ("bash", "-c", "docker ps", "a b", "$(touch injected)")
    request = runtime.PreparationRequest("sa-request", "new-request", arguments, 7)
    log_path = tmp_path / "private" / "worker.log"
    assert runtime.start_preparation(request, lock_fd=44, log_path=str(log_path)) == 123
    ((positional, options),) = spawned
    assert positional[0] == [
        sys.executable,
        "-c",
        runtime._PREPARATION_SCRIPT,
        "run",
        "--fleet-wait",
        "7",
        *arguments,
    ]
    assert options["env"]["PREPARATION_LITERAL_DATA"] == "$(touch caller-code); docker ps"
    assert options["env"][runtime.PREPARATION_ID_ENV] == "new-request"
    assert options["env"][runtime.PREPARATION_WID_ENV] == "sa-request"
    assert options["env"][runtime.PREPARATION_FD_ENV] == "44"
    assert os.environ[runtime.PREPARATION_ID_ENV] == "stale-request"
    assert options["pass_fds"] == (44,)
    assert options["start_new_session"] is True
    assert options["stdin"] == runtime.subprocess.DEVNULL
    assert options["stderr"] == runtime.subprocess.STDOUT
    assert stat.S_IMODE(log_path.stat().st_mode) == 0o600


def test_early_worker_exit_is_durable_and_a_second_exit_cannot_replace_it(tmp_path, monkeypatch):
    from cassini.fleet import launching

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    with launching.hold("sa-request", "request-id") as pending:
        launching.worker_exited(pending.wid, pending.run_id, RuntimeError("failed before worker adoption"))
        launching.worker_exited(pending.wid, pending.run_id, None)
    result = launching.result("request-id", wid="sa-request")
    assert result.phase == "failed" and result.exit_code == 2
    assert "failed before worker adoption" in result.cause
    assert result.run_id == "request-id" and result.actual_run_id is None
