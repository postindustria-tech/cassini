"""The fleet builder's fixed commands against isolated real Docker daemons."""

import os
import shlex
import subprocess
import uuid

import pytest

from cassini import daemon, runtime
from tests import capabilities, capture

pytestmark = pytest.mark.capture


@pytest.fixture(params=[False, True], ids=["rootful", "rootless"])
def builder_daemon(request, monkeypatch):
    # Reuse capture's local-daemon verification, unique ownership labels,
    # readiness check and abandoned-resource sweep for both daemon flavours.
    if request.param:
        monkeypatch.setattr(capture, "DIND_IMAGE", "docker:29-dind-rootless")
    host, cid = capture._isolated_daemon("builder-" + uuid.uuid4().hex[:8])
    try:
        yield host, cid, request.param
    finally:
        capture._docker("rm", "-f", "-v", cid, check=False)


@pytest.fixture
def builder_transport(builder_daemon, monkeypatch):
    host, cid, rootless = builder_daemon
    socket = "unix:///run/user/1000/docker.sock" if rootless else "unix:///run/user/0/docker.sock"
    capture._docker("exec", cid, "docker", "context", "create", "rootless", "--docker", "host=" + socket)
    if not rootless:
        # Present a real rootful daemon at the canonical-looking user socket;
        # the context name and endpoint shape must not substitute for /info.
        capture._docker(
            "exec", cid, "sh", "-c", "mkdir -p /run/user/0; ln -s /var/run/docker.sock /run/user/0/docker.sock"
        )
    env = dict(os.environ)
    env.pop("DOCKER_HOST", None)
    env.pop("DOCKER_CONTEXT", None)
    reached = []

    def transport(cmd, *, host, pin_docker, check, timeout=None):
        reached.append((host, pin_docker, timeout))
        # Only the SSH hop is replaced. Production scripts run unchanged in
        # the builder's own user environment with deliberately wrong ambient
        # addressing; explicit endpoint selection must still reach this daemon.
        return subprocess.run(
            [
                "docker",
                "exec",
                "-e",
                "DOCKER_HOST=" + capture.DEAD_DAEMON,
                "-e",
                "DOCKER_CONTEXT=unrelated-context",
                "-e",
                "BUILDX_BUILDER=foreign-builder",
                "-e",
                "BUILDKIT_HOST=tcp://unrelated.invalid:1234",
                cid,
                "sh",
                "-c",
                cmd,
            ],
            env=env,
            capture_output=True,
            text=True,
            check=check,
            timeout=timeout,
        )

    monkeypatch.setattr(runtime, "_run_remote", transport)
    return reached


def test_builder_requires_real_rootless_identity_and_pins_build_and_check(builder_daemon, builder_transport):
    host, cid, rootless = builder_daemon
    builder = capabilities.builder()
    endpoint = capabilities.builder().probe("this-builder", timeout=30)
    actual = capture._docker("info", "--format", "{{.Name}}|{{.ID}}|{{json .SecurityOptions}}", host=host)
    if not rootless:
        assert "name=rootless" not in actual
        assert isinstance(endpoint, subprocess.CompletedProcess)
        assert endpoint.returncode != 0 and "not rootless" in endpoint.stderr
        assert not capture._docker("image", "ls", "-q", host=host).strip()
        return
    assert "name=rootless" in actual
    assert isinstance(endpoint, daemon.BuilderEndpoint), endpoint
    assert endpoint.name == capture.daemon_name(host=host)
    assert endpoint.daemon_id == actual.split("|")[1]
    tree = "/tmp/builder; $(touch /tmp/injected)"
    dockerfile = "FROM scratch\nARG CASSINI_SRC_FINGERPRINT\nLABEL cassini.src-fingerprint=$CASSINI_SRC_FINGERPRINT\n"
    capture._docker(
        "exec",
        cid,
        "sh",
        "-c",
        f"mkdir -p {shlex.quote(tree)}; printf %s {shlex.quote(dockerfile)} "
        f">{shlex.quote(tree + '/Dockerfile.supervisor')}",
    )
    built = builder.build_supervisor(endpoint, tree, "boundary-proof")
    assert built.returncode == 0, built.stderr
    stamped = builder.check_fingerprint(endpoint, "boundary-proof")
    assert stamped.returncode == 0, stamped.stderr
    assert builder.check_fingerprint(endpoint, "another-source").returncode != 0
    assert capture._docker("exec", cid, "sh", "-c", "[ ! -e /tmp/injected ]; echo $?").strip() == "0"
    assert builder_transport == [
        ("this-builder", False, 30),
        ("this-builder", False, 30),
        ("this-builder", False, None),
        ("this-builder", False, 30),
        ("this-builder", False, None),
        ("this-builder", False, 30),
        ("this-builder", False, None),
    ]
    # A named context retargeted after the successful probe cannot send a
    # build or fingerprint read to that endpoint, even if it is reachable.
    capture._docker(
        "exec", cid, "docker", "context", "update", "rootless", "--docker", "host=unix:///var/run/docker.sock"
    )
    refused = builder.build_supervisor(endpoint, tree, "must-not-build")
    assert refused.returncode != 0 and "endpoint refused" in refused.stderr
    refused = builder.check_fingerprint(endpoint, "boundary-proof")
    assert refused.returncode != 0 and "endpoint refused" in refused.stderr
    image = capture._docker(
        "image",
        "inspect",
        "cassini-supervisor",
        "--format",
        '{{index .Config.Labels "cassini.src-fingerprint"}}',
        host=host,
    )
    assert image.strip() == "boundary-proof"
