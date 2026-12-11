"""Controller readers use a real fake-SSH process, never a network socket."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys

import pytest

from cassini import runtime
from cassini.fleet import config, controller, journal


@pytest.fixture
def fake_ssh(tmp_path, monkeypatch):
    executable = tmp_path / "ssh"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json,os,sys,time\n"
        "time.sleep(float(os.environ.get('FAKE_SSH_SLEEP','0')))\n"
        "print(json.dumps({'argv':sys.argv[1:],'stdin':sys.stdin.read()}))\n"
        "print(os.environ.get('FAKE_SSH_ERROR',''),file=sys.stderr)\n"
        "sys.exit(int(os.environ.get('FAKE_SSH_EXIT','0')))\n"
    )
    executable.chmod(0o700)
    invoke = subprocess.run

    def run(argv, *args, **kwargs):
        # Replace only the named network hop with this fixture's executable.
        # The fast-batch guard then sees the actual local process it runs.
        assert argv[0] == "ssh"
        return invoke([str(executable), *argv[1:]], *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(runtime, "on_host", lambda _: False)
    return executable


def test_controller_argv_and_stdin_survive_real_ssh_boundary(fake_ssh):
    request = {"server": "space here", "pool": "$(touch injected)", "wid": "'quoted'", "run_id": ""}
    done = controller.read_journal("root@example.example.invalid", request)
    assert done.returncode == 0
    observed = json.loads(done.stdout)
    assert json.loads(observed["stdin"]) == request
    argv = observed["argv"]
    assert "BatchMode=yes" in argv
    assert any(arg.startswith("ConnectTimeout=") for arg in argv)
    assert argv[-2] == "root@example.example.invalid"
    assert shlex.split(argv[-1])[:2] == ["python3", "-c"]
    assert "json.load(sys.stdin)" in shlex.split(argv[-1])[2]
    assert shlex.split(argv[-1])[2] == journal._CONTROLLER_READER


def test_nonzero_remote_reader_exit_is_preserved(fake_ssh, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_EXIT", "3")
    assert controller.read_journal("root@example.example.invalid", {}).returncode == 3


def test_ssh_failure_is_not_an_empty_controller_read(fake_ssh, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_EXIT", "255")
    monkeypatch.setenv("FAKE_SSH_ERROR", "permission denied")
    with pytest.raises(controller.ControllerError, match="permission denied"):
        controller.read_journal("root@example.example.invalid", {})


def test_total_timeout_ends_a_connected_but_hung_reader(fake_ssh, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_SLEEP", "10")
    with pytest.raises(controller.ControllerError, match="within 0.1s"):
        controller.read_journal("root@example.example.invalid", {}, timeout_s=0.1)


@pytest.mark.parametrize("target", ["-oProxyCommand=bad", "root@host;touch bad", "root@host\nnext", "a b", "", "u@@h"])
def test_controller_target_rejected_before_any_transport(monkeypatch, target):
    monkeypatch.setattr(runtime, "_run_remote", lambda *a, **k: pytest.fail("invalid target reached transport"))
    with pytest.raises(controller.ControllerError):
        controller.read_journal(target, {})


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), 301])
def test_controller_timeout_must_be_finite_positive_and_bounded(timeout):
    with pytest.raises(controller.ControllerError, match="timeout"):
        controller.read_journal("root@example.example.invalid", {}, timeout_s=timeout)


def test_optional_config_and_environment_override(tmp_path, monkeypatch):
    monkeypatch.delenv(controller.HOST_ENV, raising=False)
    path = tmp_path / "fleet.toml"
    path.write_text('controller_host = "root@example.example.invalid"\n')
    cfg = config.load(path)
    assert cfg.controller_host == "root@example.example.invalid"
    assert controller.configured_host(cfg.controller_host) == "root@example.example.invalid"
    monkeypatch.setenv(controller.HOST_ENV, "controller-alias")
    assert controller.configured_host(cfg.controller_host) == "controller-alias"
    path.write_text("")
    assert config.load(path).controller_host is None
    monkeypatch.delenv(controller.HOST_ENV)
    assert controller.configured_host() is None


@pytest.mark.parametrize("value", ['"-oProxyCommand=bad"', '"root@host;bad"', "7", '""'])
def test_invalid_config_endpoint_is_a_config_refusal(tmp_path, value):
    path = tmp_path / "fleet.toml"
    path.write_text(f"controller_host = {value}\n")
    with pytest.raises(config.FleetConfigError, match="controller_host"):
        config.load(path)


def test_completed_inventory_uses_only_bundled_source_and_json_data(fake_ssh):
    from pathlib import Path

    request = {
        "roots": ["/srv/$(touch injected); docker ps"],
        "manifest": "manifest.json",
        "prefix": "old-",
        "suffix": ".json",
    }
    done = controller.read_completed_inventory("worker", request)
    observed = json.loads(done.stdout)
    assert json.loads(observed["stdin"]) == request
    command = shlex.split(observed["argv"][-1])
    assert command[:4] == ["sudo", "-n", "python3", "-c"]
    assert command[4] == Path(journal.__file__).with_name("completed_inventory.py").read_text()
    assert observed["argv"][-2] == "worker"
    assert "BatchMode=yes" in observed["argv"]


@pytest.mark.parametrize("final", [False, True])
def test_controller_ingest_has_fixed_executable_search_and_literal_identity_data(fake_ssh, final):
    machine, server_id = "worker; $(touch injected)", "id with 'quotes'; docker ps"
    done = controller.ingest("controller", machine=machine, server_id=server_id, final=final)
    observed = json.loads(done.stdout)
    command = shlex.split(observed["argv"][-1])
    assert command[:4] == ["sh", "-c", runtime._CONTROLLER_INGEST_COMMAND, "cassini-ingest"]
    assert command[4:] == ["--server-id", server_id, "--json", *(["--final"] if final else []), "--", machine]
    assert observed["stdin"] == ""
    assert "BatchMode=yes" in observed["argv"]
    assert any(arg.startswith("ConnectTimeout=") for arg in observed["argv"])


@pytest.mark.parametrize("operation", ["read_completed_inventory", "ingest"])
def test_new_controller_operations_cannot_select_argv_code_or_environment(operation, tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.subprocess, "run", lambda *a, **k: pytest.fail("raw command reached execution"))
    call = getattr(controller, operation)
    for key in ("argv", "script", "executable", "env", "input_text"):
        data = (
            {"request": {}}
            if operation == "read_completed_inventory"
            else {"machine": "worker", "server_id": "id", "final": True}
        )
        with pytest.raises(TypeError):
            call("controller", **data, **{key: "docker ps"})


@pytest.mark.parametrize("operation", ["inventory", "ingest"])
def test_new_requests_preserve_ssh_failure_and_whole_call_timeout(fake_ssh, monkeypatch, operation):
    def request(timeout_s):
        if operation == "inventory":
            return controller.read_completed_inventory("worker", {}, timeout_s=timeout_s)
        return controller.ingest("controller", machine="worker", server_id="id", final=True, timeout_s=timeout_s)

    monkeypatch.setenv("FAKE_SSH_EXIT", "255")
    monkeypatch.setenv("FAKE_SSH_ERROR", "permission denied")
    with pytest.raises(controller.ControllerError, match="permission denied"):
        request(60)
    monkeypatch.setenv("FAKE_SSH_EXIT", "0")
    monkeypatch.setenv("FAKE_SSH_SLEEP", "10")
    with pytest.raises(controller.ControllerError, match="within 0.1s"):
        request(0.1)


@pytest.mark.parametrize(
    "values", [{"machine": ""}, {"server_id": "with\0nul"}, {"server_id": ["docker", "ps"]}, {"final": "false"}]
)
def test_invalid_ingestion_data_fails_before_transport(values, monkeypatch):
    monkeypatch.setattr(runtime.subprocess, "run", lambda *a, **k: pytest.fail("invalid request reached transport"))
    request = {"machine": "worker", "server_id": "id", "final": False, **values}
    with pytest.raises((ValueError, TypeError)):
        controller.ingest("controller", **request)
