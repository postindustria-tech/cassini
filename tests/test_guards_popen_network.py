"""Prove offline streaming calls are refused before an OS child can exist."""

import hashlib
import json
import os
import shlex
import subprocess
import sys

import pytest

from tests import conftest
from tests.test_guards_fleet_tests_never_read_home_credentials import _session

_ORIGINAL_POPEN_INIT = subprocess.Popen.__init__


@pytest.fixture
def refusal_frame(tmp_path):
    # Intentional refusals belong to this proof, not the enclosing test's
    # autouse frame (which must fail even when production catches an error).
    with conftest.refusing_docker_ssh(tmp_path / "refusing", tmp_path) as refused:
        yield refused


@pytest.mark.parametrize(
    "argv,env",
    [
        (["ssh", "guard-target", "true"], None),
        (("ssh", "guard-target", "true"), None),
        (["/usr/bin/ssh", "guard-target", "true"], None),
        (["rsync", "-e", "ssh -o BatchMode=yes", "src/", "guard-target:dst/"], None),
        (["docker", "--host", "ssh://guard-target", "logs", "container"], None),
        (["docker", "-Hssh://guard-target", "events"], None),
        (["docker", "--host=ssh://guard-target", "events"], None),
        (["docker", "logs", "container"], {"PATH": os.environ["PATH"], "DOCKER_HOST": "ssh://guard-target"}),
        ([b"docker", b"events"], {b"PATH": os.environb[b"PATH"], b"DOCKER_HOST": b"ssh://guard-target"}),
    ],
)
def test_offline_popen_is_refused_before_process_creation(monkeypatch, argv, env, refusal_frame):
    attempted = []

    def process_creation(*args, **kwargs):
        attempted.append(True)
        raise AssertionError("the OS process-creation boundary was reached")

    monkeypatch.setattr(subprocess.Popen, "_execute_child", process_creation)
    with pytest.raises(RuntimeError, match="network access blocked"):
        subprocess.Popen(args=argv, env=env)
    assert attempted == [], "the guard ran after process creation"


@pytest.mark.parametrize("selection", ["executable", "shell", "positional-env"])
def test_popen_calling_conventions_cannot_bypass_the_guard(monkeypatch, selection, refusal_frame):
    def process_creation(*args, **kwargs):
        pytest.fail("Popen calling convention bypassed the guard")

    monkeypatch.setattr(subprocess.Popen, "_execute_child", process_creation)
    with pytest.raises(RuntimeError, match="network access blocked"):
        if selection == "executable":
            subprocess.Popen(["alias", "guard-target", "true"], executable="/usr/bin/ssh")
        elif selection == "shell":
            subprocess.Popen("ssh guard-target true", shell=True)
        else:
            # env is the eleventh positional constructor argument.
            env = {**os.environ, "DOCKER_HOST": "ssh://guard-target"}
            env.pop("DOCKER_CONTEXT", None)
            subprocess.Popen(["docker", "events"], -1, None, None, None, None, None, True, False, None, env)


@pytest.mark.parametrize(
    "command",
    [
        ["ssh guard-target true"],
        ("ssh guard-target true", "shell-zero"),
        "exec /usr/bin/ssh guard-target true",
        "DOCKER_HOST=ssh://guard-target docker events",
        "env DOCKER_HOST=ssh://guard-target docker events",
        "true; /usr/bin/ssh guard-target true",
        "true && DOCKER_HOST=ssh://guard-target docker events",
        "DOCKER_HOST=ssh://guard-target; docker events",
        "export DOCKER_HOST=ssh://guard-target\ndocker events",
    ],
)
def test_shell_commands_are_refused_before_any_process_exists(monkeypatch, command, refusal_frame):
    def process_creation(*args, **kwargs):
        pytest.fail("shell command bypassed the constructor guard")

    monkeypatch.setattr(subprocess.Popen, "_execute_child", process_creation)
    with pytest.raises(RuntimeError, match="network access blocked"):
        subprocess.Popen(command, shell=True)
    assert refusal_frame, "a caught shell refusal would disappear at teardown"


@pytest.mark.parametrize("mode", ["sequence", "exec", "env", "literal-ssh"])
def test_real_local_shell_children_keep_their_arguments_and_output(mode):
    python = shlex.quote(sys.executable)
    command = f"{python} -c 'print(\"local child\")'"
    if mode == "sequence":
        command = [command, "shell-zero"]
    elif mode == "exec":
        command = "exec " + command
    elif mode == "env":
        command = "DOCKER_HOST=ssh://guard-target " + command
    else:
        command = "printf '%s' 'ssh'"
    with subprocess.Popen(command, shell=True, stdout=subprocess.PIPE, text=True) as child:
        assert child.args == command
        out, _ = child.communicate(timeout=10)
        assert child.returncode == 0
        assert out == ("ssh" if mode == "literal-ssh" else "local child\n")


@pytest.mark.parametrize(
    "data",
    [";", "&&", "|", "\n", "#", "x#y"],
)
def test_real_printf_separator_and_ssh_arguments_are_data(data):
    command = f"printf '%s' {shlex.quote(data)} ssh"
    with subprocess.Popen(command, shell=True, stdout=subprocess.PIPE, text=True) as child:
        assert child.args == command
        out, _ = child.communicate(timeout=10)
        assert child.returncode == 0
        assert out == data + "ssh"


def test_real_printf_escaped_separator_is_data():
    with subprocess.Popen(r"printf '%s' \; ssh", shell=True, stdout=subprocess.PIPE, text=True) as child:
        out, _ = child.communicate(timeout=10)
        assert child.returncode == 0
        assert out == ";ssh"


@pytest.mark.parametrize("mode", ["shell-path", "env-clear"])
def test_non_docker_local_child_can_still_replace_its_environment(mode):
    if mode == "shell-path":
        command = f"PATH={shlex.quote(os.defpath)} {shlex.quote(sys.executable)} -c 'print(\"local\")'"
    else:
        command = ["env", "-i", f"PATH={os.defpath}", sys.executable, "-c", 'print("local")']
    with subprocess.Popen(command, shell=mode == "shell-path", stdout=subprocess.PIPE, text=True) as child:
        assert child.args == command
        out, _ = child.communicate(timeout=10)
        assert child.returncode == 0
        assert out == "local\n"


@pytest.mark.parametrize(
    "mode",
    [
        "shell-path",
        "shell-export-path",
        "shell-same-path",
        "shell-clear",
        "env-clear",
        "env-clear-dash",
        "env-unset",
        "env-unset-attached",
        "shell-record",
    ],
)
def test_docker_environment_masking_is_refused_before_process_creation(monkeypatch, tmp_path, refusal_frame, mode):
    config = tmp_path / "docker"
    _context(config, "guard-context", "ssh://guard-target")
    env = {**os.environ, "DOCKER_CONFIG": str(config), "DOCKER_HOST": "tcp://127.0.0.1:0"}
    env.pop("DOCKER_CONTEXT", None)
    path = os.path.dirname(conftest._REAL_DOCKER) + os.pathsep + os.defpath
    docker = ["docker", "buildx", "--builder", "guard-context", "ls"]
    shell = mode.startswith("shell-")
    if mode == "shell-path":
        command = f"PATH={shlex.quote(path)} {shlex.join(docker)}"
    elif mode == "shell-export-path":
        command = f"export PATH={shlex.quote(path)}\n{shlex.join(docker)}"
    elif mode == "shell-same-path":
        command = f"PATH={shlex.quote(env['PATH'])} {shlex.join(docker)}"
    elif mode in ("shell-clear", "env-clear", "env-clear-dash"):
        flag = "-" if mode == "env-clear-dash" else "-i"
        command = ["env", flag, f"PATH={path}", f"DOCKER_CONFIG={config}", "DOCKER_HOST=tcp://127.0.0.1:0", *docker]
        if shell:
            command = shlex.join(command)
    elif mode == "env-unset":
        command = ["env", "-u", "CASSINI_FAST_BATCH_SSH_REFUSED", *docker]
    elif mode == "env-unset-attached":
        command = ["env", "-uCASSINI_FAST_BATCH_SSH_REFUSED", *docker]
    else:
        command = "CASSINI_FAST_BATCH_SSH_REFUSED=/dev/null " + shlex.join(docker)
    attempted = []

    def process_creation(*args, **kwargs):
        attempted.append(True)
        pytest.fail("masked Docker backstop reached process creation")

    monkeypatch.setattr(subprocess.Popen, "_execute_child", process_creation)
    with pytest.raises(RuntimeError, match="cannot retain refusing SSH"):
        subprocess.Popen(command, shell=shell, env=env)
    assert attempted == []
    assert any("PATH/env masking" in said for said in refusal_frame)


@pytest.mark.parametrize(
    "operands",
    [
        ["src/", "guard-target:dst/"],
        ["runner@guard-target:src/", "dst/"],
        ["--", "src/", "guard-target:dst/"],
        ["-az", "--exclude", "data:pattern", "src/", "guard-target:dst/"],
        ["src/", "runner@[::1]:dst/"],
    ],
)
def test_default_rsync_ssh_is_refused_before_process_creation(monkeypatch, operands, refusal_frame):
    def process_creation(*args, **kwargs):
        pytest.fail("implicit rsync SSH reached process creation")

    monkeypatch.setattr(subprocess.Popen, "_execute_child", process_creation)
    with pytest.raises(RuntimeError, match="network access blocked"):
        subprocess.Popen(["rsync", *operands])
    assert refusal_frame


@pytest.mark.parametrize(
    "argv",
    [
        ["rsync", "./src:local", "./dst:local"],
        ["rsync", "--exclude", "guard-target:pattern", "src/", "dst/"],
        ["rsync", "-f", "guard-target:pattern", "src/", "dst/"],
        ["rsync", "--", "./src:local", "./dst:local"],
        ["rsync", "src/", "guard-target::module"],
        ["rsync", "rsync://guard-target/module", "dst/"],
    ],
)
def test_rsync_local_paths_option_values_and_daemon_syntax_are_not_ssh(argv):
    assert conftest._rsync_ssh_host(argv) is None


@pytest.mark.parametrize("options", [["--"], ["--exclude", "guard-target:pattern"]])
def test_real_local_rsync_still_copies_files(tmp_path, options):
    src, dst = tmp_path / "src:local", tmp_path / "dst:local"
    src.mkdir()
    (src / "data").write_bytes(b"local rsync proof\n")
    with subprocess.Popen(
        ["rsync", "-a", *options, f"{src}/", f"{dst}/"], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as child:
        _, err = child.communicate(timeout=10)
        assert child.returncode == 0, err
    assert (dst / "data").read_bytes() == b"local rsync proof\n"


def test_allowed_real_child_keeps_popen_type_pipes_and_context_manager():
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; print(sys.stdin.read().upper(), end='')"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        assert isinstance(child, subprocess.Popen)
        assert subprocess.Popen[bytes] is not None
        out, _ = child.communicate("local child\n", timeout=10)
        assert out == "LOCAL CHILD\n"
        assert child.returncode == 0
    assert child.stdout.closed


@pytest.mark.parametrize("stop", ["terminate", "kill"])
def test_allowed_child_still_supports_timeout_stop_and_wait(stop):
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as child:
        with pytest.raises(subprocess.TimeoutExpired):
            child.wait(timeout=0)
        getattr(child, stop)()
        assert child.wait(timeout=10) != 0


@pytest.mark.parametrize(
    "marker",
    [
        pytest.param("network", marks=pytest.mark.network),
        pytest.param("capture", marks=pytest.mark.capture),
        pytest.param("tui", marks=pytest.mark.tui),
    ],
)
def test_opt_in_popen_keeps_the_original_constructor_and_can_launch(monkeypatch, marker):
    assert subprocess.Popen.__init__ is _ORIGINAL_POPEN_INIT

    class ProcessCreationReached(Exception):
        pass

    def process_creation(*args, **kwargs):
        raise ProcessCreationReached(marker)

    monkeypatch.setattr(subprocess.Popen, "_execute_child", process_creation)
    with pytest.raises(ProcessCreationReached, match=marker):
        subprocess.Popen(["docker", "--host", "ssh://guard-target", "events"])


def _context(config, name, host):
    meta = config / "contexts" / "meta" / hashlib.sha256(name.encode()).hexdigest() / "meta.json"
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(json.dumps({"Name": name, "Endpoints": {"docker": {"Host": host}}}))


@pytest.mark.parametrize("selection", ["flag", "short-flag", "env", "current", "config-flag", "relative-config"])
def test_ssh_context_is_rejected_before_creation(monkeypatch, tmp_path, selection, refusal_frame):
    config = tmp_path / "docker"
    _context(config, "guard-context", "ssh://guard-target")
    env = {**os.environ, "DOCKER_CONFIG": str(config), "DOCKER_HOST": "tcp://127.0.0.1:0"}
    env.pop("DOCKER_CONTEXT", None)
    argv = ["docker"]
    cwd = None
    if selection in ("flag", "short-flag"):
        argv += ["--context" if selection == "flag" else "-c", "guard-context"]
    elif selection in ("env", "relative-config"):
        env.pop("DOCKER_HOST")
        env["DOCKER_CONTEXT"] = "guard-context"
        if selection == "relative-config":
            env["DOCKER_CONFIG"] = "docker"
            cwd = tmp_path
    else:
        env.pop("DOCKER_HOST")
        (config / "config.json").write_text(json.dumps({"currentContext": "guard-context"}))
        if selection == "config-flag":
            argv += ["--config", str(config)]
            env["DOCKER_CONFIG"] = str(tmp_path / "other-config")
    argv += ["events"]

    def process_creation(*args, **kwargs):
        pytest.fail("ssh context reached process creation")

    monkeypatch.setattr(subprocess.Popen, "_execute_child", process_creation)
    with pytest.raises(RuntimeError, match="ssh://guard-target"):
        subprocess.Popen(argv, env=env, cwd=cwd)


def test_inherited_ssh_host_is_rejected_before_creation(monkeypatch, refusal_frame):
    monkeypatch.setenv("DOCKER_HOST", "ssh://guard-target")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)

    def process_creation(*args, **kwargs):
        pytest.fail("inherited SSH host reached process creation")

    monkeypatch.setattr(subprocess.Popen, "_execute_child", process_creation)
    with pytest.raises(RuntimeError, match="ssh://guard-target"):
        subprocess.Popen(["docker", "events"])


def test_relative_docker_executable_is_resolved_in_the_child_cwd(monkeypatch, tmp_path, refusal_frame):
    (tmp_path / "docker").symlink_to(conftest._REAL_DOCKER)
    env = {**os.environ, "DOCKER_HOST": "ssh://guard-target"}
    env.pop("DOCKER_CONTEXT", None)

    def process_creation(*args, **kwargs):
        pytest.fail("relative Docker executable bypassed the guard")

    monkeypatch.setattr(subprocess.Popen, "_execute_child", process_creation)
    with pytest.raises(RuntimeError, match="ssh://guard-target"):
        subprocess.Popen(["./docker", "events"], env=env, cwd=tmp_path)


def test_ssh_host_environment_precedes_a_local_context_environment(monkeypatch, tmp_path, refusal_frame):
    config = tmp_path / "docker"
    _context(config, "guard-local", "tcp://127.0.0.1:0")
    env = {
        **os.environ,
        "DOCKER_CONFIG": str(config),
        "DOCKER_CONTEXT": "guard-local",
        "DOCKER_HOST": "ssh://guard-target",
    }

    def process_creation(*args, **kwargs):
        pytest.fail("SSH host hidden by a context environment reached process creation")

    monkeypatch.setattr(subprocess.Popen, "_execute_child", process_creation)
    with pytest.raises(RuntimeError, match="ssh://guard-target"):
        subprocess.Popen(["docker", "events"], env=env)


@pytest.mark.dind
@pytest.mark.parametrize("selection", ["env", "flag", "context", "context-env", "current-context", "host-over-context"])
def test_real_isolated_tcp_daemon_can_be_read_with_popen(scenario_daemon, selection, tmp_path):
    env = {**os.environ, "DOCKER_HOST": scenario_daemon.host if selection == "env" else "ssh://guard-target"}
    env.pop("DOCKER_CONTEXT", None)
    argv = ["docker"]
    if selection in ("flag", "host-over-context"):
        # A CLI host overrides both ambient host and ambient context.
        config = tmp_path / "docker"
        _context(config, "guard-remote", "ssh://guard-target")
        env.update(DOCKER_CONFIG=str(config), DOCKER_CONTEXT="guard-remote")
        if selection == "flag":
            argv += ["--host", scenario_daemon.host]
        else:
            env["DOCKER_HOST"] = scenario_daemon.host
    elif selection in ("context", "context-env", "current-context"):
        config = tmp_path / "docker"
        _context(config, "guard-local", scenario_daemon.host)
        env["DOCKER_CONFIG"] = str(config)
        if selection == "context":
            argv += ["--context", "guard-local"]
        elif selection == "context-env":
            env.pop("DOCKER_HOST")
            env["DOCKER_CONTEXT"] = "guard-local"
        else:
            env.pop("DOCKER_HOST")
            (config / "config.json").write_text(json.dumps({"currentContext": "guard-local"}))
    argv += ["info", "--format", "{{.Name}}"]
    with subprocess.Popen(
        argv,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as child:
        out, err = child.communicate(timeout=20)
        assert child.returncode == 0, err
        assert out.strip() and scenario_daemon.cid.startswith(out.strip())


def test_real_local_docker_metadata_does_not_connect_to_ambient_ssh(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "ssh://guard-target")
    with subprocess.Popen(["docker", "--version"], stdout=subprocess.PIPE, text=True) as child:
        out, _ = child.communicate(timeout=10)
        assert child.returncode == 0
        assert out.startswith("Docker version")


def test_test_owned_docker_process_is_preserved(tmp_path):
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\nprintf 'own local executable\\n'\n")
    docker.chmod(0o755)
    with subprocess.Popen(
        [docker, "events"],
        env={**os.environ, "DOCKER_HOST": "ssh://guard-target"},
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        out, _ = child.communicate(timeout=10)
        assert child.returncode == 0
        assert out == "own local executable\n"


def test_tests_own_direct_ssh_remains_a_local_process(tmp_path):
    ssh = tmp_path / "ssh"
    ssh.write_text("#!/bin/sh\nprintf 'own local executable\\n'\n")
    ssh.chmod(0o755)
    with subprocess.Popen([ssh], stdout=subprocess.PIPE, text=True) as child:
        out, _ = child.communicate(timeout=10)
        assert child.returncode == 0
        assert out == "own local executable\n"


def test_context_creation_with_ssh_metadata_is_still_local(tmp_path):
    env = {**os.environ, "DOCKER_CONFIG": str(tmp_path / "docker"), "DOCKER_HOST": "ssh://guard-target"}
    with subprocess.Popen(
        ["docker", "context", "create", "guard-context", "--docker", "host=ssh://guard-target"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as child:
        out, err = child.communicate(timeout=10)
        assert child.returncode == 0, err
        assert "guard-context" in out


def test_real_docker_can_use_a_tests_own_ssh(tmp_path, refusal_frame):
    ssh = tmp_path / "bin" / "ssh"
    ssh.parent.mkdir()
    record = tmp_path / "own-ssh.log"
    ssh.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" > "{record}"\nexit 255\n')
    ssh.chmod(0o755)
    env = {
        **os.environ,
        "DOCKER_HOST": "ssh://guard-target",
        "PATH": f"{ssh.parent}{os.pathsep}{os.environ['PATH']}",
    }
    env.pop("DOCKER_CONTEXT", None)
    with subprocess.Popen(["docker", "ps"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        child.communicate(timeout=10)
        assert child.returncode != 0
    assert "guard-target" in record.read_text()
    assert refusal_frame == []


def test_buildx_cannot_visit_an_ssh_context_behind_a_local_default(monkeypatch, tmp_path, refusal_frame):
    config = tmp_path / "docker"
    _context(config, "guard-context", "ssh://guard-target")
    env = {**os.environ, "DOCKER_CONFIG": str(config), "DOCKER_HOST": "tcp://127.0.0.1:0"}
    env.pop("DOCKER_CONTEXT", None)

    def process_creation(*args, **kwargs):
        pytest.fail("buildx reached process creation with an SSH context")

    monkeypatch.setattr(subprocess.Popen, "_execute_child", process_creation)
    with pytest.raises(RuntimeError, match="ssh://guard-target"):
        subprocess.Popen(["docker", "buildx", "ls"], env=env)


@pytest.mark.parametrize("transport", ["docker", "ssh", "rsync"])
def test_swallowed_popen_refusal_still_fails_the_ordinary_test(tmp_path, transport):
    outcomes = _session(
        tmp_path,
        f"TRANSPORT = {transport!r}\n"
        + """\
import os
import subprocess

def test_swallowed(monkeypatch):
    def process_creation(*args, **kwargs):
        raise AssertionError("OS process creation must never be reached")
    monkeypatch.setattr(subprocess.Popen, "_execute_child", process_creation)
    env = {**os.environ, "DOCKER_HOST": "ssh://guard-target"}
    env.pop("DOCKER_CONTEXT", None)
    commands = {
        "docker": ["docker", "events"],
        "ssh": ["ssh", "guard-target", "true"],
        "rsync": ["rsync", "src/", "guard-target:dst/"],
    }
    try:
        subprocess.Popen(commands[TRANSPORT], env=env)
    except Exception:
        pass
""",
        conftest="from tests.conftest import _no_network_in_fast_batch\n",
    )
    assert outcomes["test_swallowed"] != "passed", "caught Popen refusal disappeared without failing the test"
    assert "cassini-g1lt" in outcomes["test_swallowed"]
    assert "guard-target" in outcomes["test_swallowed"]


def test_real_buildx_plugin_ssh_is_refused_and_collected_at_teardown(tmp_path):
    config = tmp_path / "docker"
    _context(config, "guard-context", "ssh://guard-target")
    plugins = os.path.join(os.path.dirname(os.path.dirname(conftest._REAL_DOCKER)), "cli-plugins")
    (config / "config.json").write_text(json.dumps({"cliPluginsExtraDirs": [plugins]}))
    # Even a broken guard cannot reach a host: this local sentinel is the
    # only fallback ssh. It is outside this proof's declared test-owned root
    # so the guard must install its own refusing ssh before the real plugin.
    sentinel = tmp_path / "sentinel" / "ssh"
    sentinel.parent.mkdir()
    escaped = tmp_path / "guard-bypassed"
    sentinel.write_text(f'#!/bin/sh\ntouch "{escaped}"\nexit 255\n')
    sentinel.chmod(0o755)
    env = {
        **os.environ,
        "DOCKER_CONFIG": str(config),
        "DOCKER_HOST": "tcp://127.0.0.1:0",
        "PATH": f"{sentinel.parent}{os.pathsep}{os.environ['PATH']}",
    }
    env.pop("DOCKER_CONTEXT", None)
    root = tmp_path / "refusing"
    with conftest.refusing_docker_ssh(root, tmp_path / "test-owned") as refused:
        with subprocess.Popen(
            ["docker", "buildx", "--builder", "guard-context", "ls"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as child:
            out, err = child.communicate(timeout=20)
            assert child.returncode == 0, (out, err)
    assert not escaped.exists(), "the plugin bypassed the guard's refusing ssh"
    assert any("guard-target" in hop for hop in refused), (out, err, refused)
    assert not list(root.glob("*.refused")), "a Popen refusal record outlived teardown"
