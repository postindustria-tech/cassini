"""A real daemon build, digest confirmation and container handoff with a leaked helper."""

import json
import os
import shutil
import sys

import pytest

from cassini import daemon, images, runtime
from tests import capabilities, capture, worlds
from tests.test_build_process_lifetime import _assert_helper_stopped
from tests.worlds import aim_cassini_at

pytestmark = pytest.mark.capture
scenario_daemon = worlds.scenario_daemon


@pytest.fixture
def helper_program(tmp_path):
    helper = tmp_path / "helper.py"
    helper.write_text(
        "import time\nfrom pathlib import Path\n"
        f"root = Path({str(tmp_path)!r})\n"
        "deadline = time.monotonic() + 15\n"
        "while not (root / 'release-helper').exists() and time.monotonic() < deadline:\n"
        "    time.sleep(.01)\n"
        "(root / 'helper-ended-itself').touch()\n"
    )
    yield helper
    (tmp_path / "release-helper").touch()


def test_real_build_and_supervisor_container_handoff_with_inherited_output(
    monkeypatch, tmp_path, scenario_daemon, helper_program
):
    endpoint = scenario_daemon
    aim_cassini_at(monkeypatch, endpoint)
    expected = capture.require_isolated_daemon(endpoint.host, endpoint.cid)
    # This test checks build-process lifetime, with the daemon independently
    # identified above. It does not substitute a build or image-inspection reply.
    monkeypatch.setattr(runtime, "handshake", lambda: {"Name": expected})
    real_docker = shutil.which("docker")
    assert real_docker
    shim = tmp_path / "bin"
    shim.mkdir()
    executable = shim / "docker"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import os, subprocess, sys\nfrom pathlib import Path\n"
        f"real = {real_docker!r}\n"
        "if sys.argv[1:2] != ['build']: os.execv(real, [real, *sys.argv[1:]])\n"
        "done = subprocess.run([real, *sys.argv[1:]], check=False)\n"
        f"helper = subprocess.Popen([sys.executable, {str(helper_program)!r}])\n"
        f"Path({str(tmp_path / 'helper.pid')!r}).write_text(str(helper.pid))\n"
        "sys.exit(done.returncode)\n"
    )
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    source = tmp_path / "source"
    source.mkdir()
    (source / "Dockerfile.supervisor").write_text(
        'FROM alpine\nRUN printf "handoff-reached" > /handoff\n'
        'ENTRYPOINT ["/bin/sh", "-c", "cat /handoff"]\n'
        "ARG CASSINI_SRC_FINGERPRINT\nLABEL cassini.src-fingerprint=$CASSINI_SRC_FINGERPRINT\n"
    )
    observer, mutator = capabilities.observer(), capabilities.mutator()
    digest = images.assert_image_matches_source(observer, mutator, repo_root=str(source))
    assert not (tmp_path / "helper-ended-itself").exists(), "build waited for helper EOF"
    _assert_helper_stopped(tmp_path)
    assert digest.startswith("sha256:")
    name = f"cassini-build-handoff-{endpoint.session}"
    spec = daemon.SupervisorSpec(
        name=name,
        labels={capture.CAPTURE_LABEL: endpoint.session},
        pids_limit="128",
        socket="/var/run/docker.sock",
        base="/tmp/handoff",
        workdir="/tmp/handoff",
        workdir_mount=None,
        expected_daemon=expected,
        forward={},
        image=digest,
        command=(),
    )
    reference = mutator.run_supervisor(spec)
    assert reference.name == name
    assert capture._docker("wait", name, host=endpoint.host).strip() == "0"
    assert capture._docker("logs", name, host=endpoint.host) == "handoff-reached"
    inspection = json.loads(capture._docker("inspect", name, host=endpoint.host))[0]
    assert inspection["Image"] == digest
    assert capture.require_isolated_daemon(endpoint.host, endpoint.cid) == expected
