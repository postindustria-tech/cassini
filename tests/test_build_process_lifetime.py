"""Real exited Docker child / live helper reproduction, without a Docker daemon.

The only fake is the docker executable. It forks an actual helper which keeps
the build's stdout/stderr open after its parent exits, as Docker Desktop did.
The test never releases that helper until the build has returned or failed.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cassini import daemon

pytestmark = pytest.mark.serial

_DOCKER = (
    r"""
import json, os, signal, subprocess, sys, time
from pathlib import Path
root = Path(os.environ['BUILD_TEST_ROOT'])
config = json.loads((root / 'config.json').read_text())
(root / 'invocation.json').write_text(json.dumps({
    'argv': sys.argv[1:], 'config': os.environ.get('DOCKER_CONFIG'),
    'host': os.environ.get('DOCKER_HOST'), 'parent': os.getpid(),
}))
helper = subprocess.Popen([sys.executable, '-c', """
    + repr(r"""
import os, time
from pathlib import Path
root = Path(os.environ['BUILD_TEST_ROOT'])
(root / 'helper.pid').write_text(str(os.getpid()))
(root / 'helper-ready').touch()
deadline = time.monotonic() + 15
while not (root / 'release').exists() and time.monotonic() < deadline:
    time.sleep(.01)
""")
    + r"""])
while not (root / 'helper-ready').exists():
    time.sleep(.01)
print('sha256:' + 'a' * 64, flush=True)
print('actual build diagnostic', file=sys.stderr, flush=True)
(root / 'parent-ready').touch()
if config.get('hold_parent'):
    while not (root / 'release').exists():
        time.sleep(.01)
sys.exit(config.get('returncode', 0))
"""
)

_DRIVER = r"""
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from cassini import daemon, lifecycle, runtime
from tests import capabilities
root = Path(sys.argv[2])
# Only identity is simulated. The public capability runs its real subprocess.
runtime.handshake = lambda: True
runtime.docker_env = lambda: dict(os.environ)
daemon._IMAGE_BUILD_TIMEOUT = json.loads((root / 'config.json').read_text()).get('timeout', 10)
try:
    def build():
        return capabilities.mutator().build_image(
            dockerfile=str(root / 'Dockerfile with spaces'), tag='test-owned-build',
            context=str(root), build_args={'FILTER': 'one and two'},
        )
    if json.loads((root / 'config.json').read_text()).get('lifecycle'):
        lifecycle.rebuild_if_stale('test-owned-build', stamped='old', current='new', build=build)
        raise AssertionError('failed build was accepted')
    result = build()
    answer = {'rc': result.returncode, 'stdout': result.stdout, 'stderr': result.stderr}
except BaseException as error:
    answer = {'error': type(error).__name__, 'message': str(error)}
(root / 'answer.json').write_text(json.dumps(answer))
"""


def _wait_for(path: Path, child: subprocess.Popen) -> None:
    deadline = time.monotonic() + 5
    while not path.exists():
        assert child.poll() is None, child.communicate()
        if time.monotonic() >= deadline:
            pytest.fail(f"child did not reach {path.name}")
        time.sleep(0.01)


@pytest.fixture
def build_process(tmp_path):
    """The fixture owns only these children; release every held helper on failure."""
    executable = tmp_path / "docker"
    executable.write_text(f"#!{sys.executable}\n" + _DOCKER)
    executable.chmod(0o700)
    children = []

    def start(**config):
        (tmp_path / "config.json").write_text(json.dumps(config))
        docker_config = tmp_path / "private-docker-config"
        docker_config.mkdir()
        (docker_config / "config.json").write_text('{"credsStore":"unchanged-test-helper"}')
        child = subprocess.Popen(
            [sys.executable, "-c", _DRIVER, str(Path(daemon.__file__).resolve().parent.parent), str(tmp_path)],
            env={
                **os.environ,
                "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
                "BUILD_TEST_ROOT": str(tmp_path),
                "DOCKER_CONFIG": str(docker_config),
                "DOCKER_HOST": "unix:///test-owned-nonexistent-daemon",
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        children.append(child)
        _wait_for(tmp_path / "parent-ready", child)
        return child

    yield start
    (tmp_path / "release").touch()
    for child in children:
        try:
            child.communicate(timeout=5)
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
                child.communicate()


def _assert_helper_stopped(root: Path) -> None:
    pid = int((root / "helper.pid").read_text())
    deadline = time.monotonic() + 3
    while True:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True)
        if result.returncode or result.stdout.strip().startswith("Z"):
            return  # A non-child zombie is no longer executing or holding descriptors.
        if time.monotonic() >= deadline:
            pytest.fail(f"the build left its helper {pid} running")
        time.sleep(0.01)


@pytest.mark.parametrize("returncode", [0, 7])
def test_exited_build_does_not_wait_for_helper_pipe_eof(build_process, tmp_path, returncode):
    child = build_process(returncode=returncode)
    child.communicate(timeout=3)
    assert not (tmp_path / "release").exists()
    answer = json.loads((tmp_path / "answer.json").read_text())
    assert answer == {"rc": returncode, "stdout": "sha256:" + "a" * 64 + "\n", "stderr": "actual build diagnostic\n"}
    _assert_helper_stopped(tmp_path)
    invocation = json.loads((tmp_path / "invocation.json").read_text())
    assert invocation["argv"] == [
        "build",
        "-q",
        "-f",
        str(tmp_path / "Dockerfile with spaces"),
        "--build-arg",
        "FILTER=one and two",
        "-t",
        "test-owned-build",
        str(tmp_path),
    ]
    config = tmp_path / "private-docker-config"
    assert invocation["config"] == str(config)
    assert invocation["host"] == "unix:///test-owned-nonexistent-daemon"
    assert (config / "config.json").read_text() == '{"credsStore":"unchanged-test-helper"}'


def test_build_deadline_stops_the_client_and_its_helper(build_process, tmp_path):
    child = build_process(hold_parent=True, timeout=0.5)
    child.communicate(timeout=3)
    answer = json.loads((tmp_path / "answer.json").read_text())
    assert answer["error"] == "RuntimeError"
    assert "timed out" in answer["message"]
    assert "Refusing to launch" in answer["message"]
    assert "actual build diagnostic" in answer["message"]
    _assert_helper_stopped(tmp_path)


def test_interrupted_build_stops_its_helper(build_process, tmp_path):
    child = build_process(hold_parent=True)
    child.send_signal(signal.SIGINT)
    child.communicate(timeout=3)
    answer = json.loads((tmp_path / "answer.json").read_text())
    assert answer["error"] == "KeyboardInterrupt"
    _assert_helper_stopped(tmp_path)


def test_failed_build_refuses_the_existing_stale_image(build_process, tmp_path):
    child = build_process(returncode=7, lifecycle=True)
    child.communicate(timeout=3)
    answer = json.loads((tmp_path / "answer.json").read_text())
    assert answer["error"] == "RuntimeError"
    assert "rc=7" in answer["message"]
    assert "actual build diagnostic" in answer["message"]
    assert "Refusing to launch" in answer["message"]
    _assert_helper_stopped(tmp_path)


def test_build_cleanup_does_not_touch_an_unrelated_process(build_process, tmp_path):
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    try:
        child = build_process(returncode=0)
        child.communicate(timeout=3)
        assert json.loads((tmp_path / "answer.json").read_text())["rc"] == 0
        _assert_helper_stopped(tmp_path)
        assert unrelated.poll() is None
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=3)
