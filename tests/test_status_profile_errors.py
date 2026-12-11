"""Status refuses a broken current profile before choosing or reading a machine."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest
from typer.testing import CliRunner

from cassini import main, profile, runtime
from cassini.fleet import launching
from tests import capabilities

BASE = 'compose_file = "x.yml"\nservice = "tests"\nid_prefix = "acme-"\n'
BAD_PROFILES = [
    pytest.param("this is not valid toml = [", "not valid TOML", id="malformed-toml"),
    *[
        pytest.param(BASE + '[machine_types.x]\nmeasured = "test"\n' + line, complaint, id=name)
        for line, complaint, name in [
            ('env = { "E2E-WORKERS" = 2 }', "E2E-WORKERS", "bad-name"),
            ("env = { E2E_WORKERS = true }", "E2E_WORKERS", "bool"),
            ("env = { E2E_WORKERS = -1 }", "E2E_WORKERS", "negative"),
            ('env = { E2E_WORKERS = "" }', "E2E_WORKERS", "empty-string"),
            ("env = { E2E_WORKERS = 2.5 }", "E2E_WORKERS", "float"),
            ("env = { E2E_WORKERS = [2] }", "E2E_WORKERS", "list"),
            ('env = "E2E_WORKERS=2"', "`env`", "not-a-table"),
        ]
    ],
]


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
    monkeypatch.delenv(profile.ENV_VAR, raising=False)
    monkeypatch.delenv(runtime.HOST_ENV, raising=False)
    monkeypatch.delenv(runtime.HOST_ORIGIN_ENV, raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return tmp_path


@pytest.mark.parametrize("body,complaint", BAD_PROFILES)
@pytest.mark.parametrize("command", ["status", "fetch"])
@pytest.mark.parametrize("json_", [False, True])
@pytest.mark.parametrize("explicit_host", [False, True])
def test_invalid_profile_is_one_stderr_line_before_machine_access(
    checkout, monkeypatch, body, complaint, command, json_, explicit_host
):
    source = checkout / profile.LOCAL_NAME
    source.write_text(body)
    if explicit_host:
        monkeypatch.setenv(runtime.HOST_ENV, "unused.invalid")

    def machine_access(*args, **kwargs):
        pytest.fail("a refused profile reached machine selection or access")

    monkeypatch.setattr(main, "resolve_run_host", machine_access)
    monkeypatch.setattr(main.daemon, "observer", machine_access)
    result = CliRunner().invoke(main.app, [command, *(["--json"] if json_ else [])])

    assert result.exit_code == 2, repr(result.exception)
    assert result.stdout == ""
    assert len(result.stderr.splitlines()) == 1, result.stderr
    assert result.stderr.startswith("invalid cassini profile: ")
    assert str(source) in result.stderr
    assert complaint in result.stderr


@pytest.mark.parametrize("command", ["status", "fetch"])
@pytest.mark.parametrize("named", [False, True])
def test_profiled_worktree_and_explicit_pending_id_remain_addressable(checkout, monkeypatch, command, named):
    (checkout / profile.LOCAL_NAME).write_text(BASE)
    wid = main.worktree_id(str(checkout))
    assert wid.startswith("acme-")
    if named:
        # A run named explicitly belongs to its own checkout; the caller's
        # current profile need not be usable (or even related).
        (checkout / profile.LOCAL_NAME).write_text("this is not valid toml = [")

    def machine_access(*args, **kwargs):
        pytest.fail("a pending local launch must not read a machine")

    monkeypatch.setattr(main.daemon, "observer", machine_access)
    with launching.hold(wid, "abcdef12000000000000000000000001"):
        result = CliRunner().invoke(main.app, [command, "--json", *([wid] if named else [])])
    assert result.exit_code == 0, repr(result.exception)
    report = json.loads(result.stdout)
    assert report["wid"] == wid
    assert report["run_id"] == "abcdef12000000000000000000000001"
    assert report["state"] == "running"


@pytest.mark.parametrize("boundary", ["_pending_run_report", "_preparation_failure_report", "_per_run"])
def test_unrelated_preamble_runtime_errors_propagate(checkout, monkeypatch, boundary):
    monkeypatch.setattr(main, "_pending_run_report", lambda id_: None)
    monkeypatch.setattr(main, "_preparation_failure_report", lambda id_: None)
    failure = RuntimeError("unexpected runtime failure")

    def fail(id_):
        raise failure

    monkeypatch.setattr(main, boundary, fail)
    result = CliRunner().invoke(main.app, ["status"])
    assert result.exit_code == 1
    assert result.exception is failure
    assert "invalid cassini profile" not in result.stderr


@pytest.mark.parametrize("error_type", [RuntimeError, profile.ProfileError])
def test_errors_after_profile_loading_are_not_relabelled(checkout, monkeypatch, error_type):
    monkeypatch.setattr(main, "_pending_run_report", lambda id_: None)
    monkeypatch.setattr(main, "_preparation_failure_report", lambda id_: None)
    # No reader is used: the archive lookup fails before reconciliation.
    host = main.RunHost("unused.invalid", None, None, ())
    reader = capabilities.observer()
    monkeypatch.setattr(main, "_per_run", lambda id_: main.PerRun(id_, "sa-example", host, reader))
    failure = error_type("unexpected archive failure")

    def fail(per_run):
        raise failure

    monkeypatch.setattr(main, "_archived_run", fail)
    result = CliRunner().invoke(main.app, ["status"])
    assert result.exit_code == 1
    assert result.exception is failure
    assert "invalid cassini profile" not in result.stderr


@pytest.mark.parametrize("body,complaint", [BAD_PROFILES[0], BAD_PROFILES[2]])
@pytest.mark.parametrize("command", ["status", "fetch"])
@pytest.mark.parametrize("explicit_host", [False, True])
def test_real_cli_process_emits_no_traceback(checkout, body, complaint, command, explicit_host):
    source = checkout / profile.LOCAL_NAME
    source.write_text(body)
    env = dict(os.environ, HOME=str(checkout), XDG_CONFIG_HOME=str(checkout), XDG_STATE_HOME=str(checkout))
    if explicit_host:
        env[runtime.HOST_ENV] = "unused.invalid"
    result = subprocess.run(
        [sys.executable, "-c", "from cassini.main import app; app()", command, "--json"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 2, result.stderr
    assert result.stdout == ""
    assert len(result.stderr.splitlines()) == 1, result.stderr
    assert result.stderr.startswith("invalid cassini profile: ")
    assert str(source) in result.stderr and complaint in result.stderr
