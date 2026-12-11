"""Fresh builders must prove their own rootless endpoint before any build.

The SSH hop alone is replaced. Production scripts run in bash against a
stateful test-owned Docker executable; changing that state models the context
or daemon moving between the handshake, build and fingerprint check.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import pytest

from cassini import runtime, sync
from cassini.fleet import source as source_mod
from tests import capabilities
from tests.fleet_cassini import FINGERPRINT
from tests.fleet_cassini import source as supervisor_source

# These integration checks run real shell/SSH-shaped processes with a short
# startup deadline. Keep that deadline meaningful in the serial acceptance
# batch instead of spending it competing with the fast batch's xdist workers.
pytestmark = pytest.mark.serial


@pytest.fixture
def builder_world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    state_file = tmp_path / "state.json"
    calls = tmp_path / "calls.jsonl"
    state = {
        "endpoint": f"unix:///run/user/{os.getuid()}/docker.sock",
        "name": "builder-one",
        "daemon_id": "daemon-one",
        "options": ["name=rootless", "name=seccomp,profile=builtin"],
    }
    state_file.write_text(json.dumps(state))
    docker = tmp_path / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "state = json.loads(Path(os.environ['BUILDER_STATE']).read_text())\n"
        "args = sys.argv[1:]\n"
        "with Path(os.environ['BUILDER_CALLS']).open('a') as out: out.write(json.dumps(args) + '\\n')\n"
        "if args[:2] == ['context', 'inspect']:\n"
        "    print(state['endpoint'])\n"
        "elif 'info' in args:\n"
        "    print(state.get('reply', state['name'] + '|' + state['daemon_id'] + '|' + json.dumps(state['options'])))\n"
        "elif 'build' in args:\n"
        "    state['built'] = True\n"
        "    state['build_env'] = {key: os.environ.get(key) for key in ['BUILDX_BUILDER', 'BUILDKIT_HOST']}\n"
        "    if 'after_build' in state: state.update(state['after_build'])\n"
        "    Path(os.environ['BUILDER_STATE']).write_text(json.dumps(state))\n"
        "elif 'inspect' in args:\n"
        f"    print({json.dumps({'cassini.src-fingerprint': FINGERPRINT})!r})\n"
    )
    docker.chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "BUILDER_STATE": str(state_file),
        "BUILDER_CALLS": str(calls),
        # Ambient daemon addressing must never affect the explicit builder.
        "DOCKER_HOST": "tcp://unrelated.invalid:2375",
        "DOCKER_CONTEXT": "unrelated-context",
        "BUILDX_BUILDER": "another-builder",
        "BUILDKIT_HOST": "tcp://unrelated.invalid:1234",
    }
    transport_calls = []

    def transport(cmd, *, host, pin_docker=True, check=True, timeout=None):
        transport_calls.append((host, pin_docker, timeout))
        if timeout is not None and json.loads(state_file.read_text()).get("timeout"):
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.run(
            ["bash", "-c", cmd], env=env, capture_output=True, text=True, check=check, timeout=timeout
        )

    shipped = []

    def push(host, local_dir, remote_dir):
        shipped.append((host, local_dir, remote_dir))
        shutil.copytree(local_dir, home / "cassini-fleet-bake-supervisor", dirs_exist_ok=True)
        changed = json.loads(state_file.read_text())
        if "after_probe" in changed:
            changed.update(changed["after_probe"])
            state_file.write_text(json.dumps(changed))
        return None

    monkeypatch.setattr(runtime, "_run_remote", transport)
    monkeypatch.setattr(sync, "rsync_push_tree", push)
    monkeypatch.setattr(source_mod, "image_fingerprint", lambda root: FINGERPRINT)
    # Walk the real bounded polling loop without a wall-clock wait on refusals.
    from tests.test_fleet_supervisor_bake import _Clock

    monkeypatch.setattr(source_mod, "time", _Clock(0.1))
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "Dockerfile.supervisor").write_text("FROM scratch\n")

    class World:
        def change(self, **kw):
            state.update(kw)
            state_file.write_text(json.dumps(state))

        def build(self):
            return source_mod.SshSupervisorBuild(capabilities.builder()).build(
                "fresh-builder", supervisor_source(root=str(tree)), timeout_s=2
            )

        def build_env(self):
            return json.loads(state_file.read_text())["build_env"]

        def commands(self):
            return [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []

    world = World()
    world.shipped = shipped
    world.home = home
    world.transport_calls = transport_calls
    return world


@pytest.mark.parametrize(
    "change, evidence",
    [
        ({"options": []}, "rootless"),
        ({"options": ["name=rootless-fake"]}, "rootless"),
        ({"endpoint": "unix:///var/run/docker.sock"}, "endpoint"),
        ({"endpoint": "tcp://another-builder:2375"}, "endpoint"),
        ({"name": ""}, "identity"),
        ({"daemon_id": ""}, "identity"),
        ({"reply": "not an identity"}, "identity"),
    ],
)
def test_unverified_builder_cannot_receive_source_or_build(builder_world, change, evidence):
    builder_world.change(**change)
    why = builder_world.build()
    assert why is not None and evidence in why.lower(), why
    assert builder_world.shipped == []
    assert not any("build" in args for args in builder_world.commands())


@pytest.mark.parametrize("point", ["after_probe", "after_build"])
@pytest.mark.parametrize(
    "change",
    [
        {"endpoint": "unix:///var/run/docker.sock"},
        {"endpoint": "tcp://another-builder:2375"},
        {"name": "builder-two"},
        {"daemon_id": "daemon-two"},
        {"options": []},
    ],
)
def test_drift_is_refused_and_the_shipped_tree_is_always_removed(builder_world, point, change):
    builder_world.change(**{point: change})
    why = builder_world.build()
    assert why is not None and ("identity" in why.lower() or "endpoint" in why.lower()), why
    commands = builder_world.commands()
    assert sum("build" in args for args in commands) == (point == "after_build")
    assert not any("image" in args for args in commands), "fingerprint check ran after drift"
    assert not (builder_world.home / "cassini-fleet-bake-supervisor").exists()


def test_verified_builder_builds_and_checks_only_its_pinned_endpoint(builder_world):
    assert builder_world.build() is None
    commands = builder_world.commands()
    mutations = [args for args in commands if "build" in args or "image" in args]
    assert len(mutations) == 2
    assert builder_world.build_env() == {"BUILDX_BUILDER": None, "BUILDKIT_HOST": None}
    for args in mutations:
        assert args[:2] == ["--host", f"unix:///run/user/{os.getuid()}/docker.sock"]
    assert {host for host, _, _ in builder_world.transport_calls} == {"fresh-builder"}
    assert all(not pin for _, pin, _ in builder_world.transport_calls)
    assert not (builder_world.home / "cassini-fleet-bake-supervisor").exists()


@pytest.mark.parametrize("point", ["after_probe", "after_build"])
def test_verification_timeout_is_bounded_and_still_removes_the_source(builder_world, point):
    builder_world.change(**{point: {"timeout": True}})
    why = builder_world.build()
    assert why is not None and "identity probe did not answer within 30s" in why
    assert not (builder_world.home / "cassini-fleet-bake-supervisor").exists()
    commands = builder_world.commands()
    assert sum("build" in args for args in commands) == (point == "after_build")
    assert not any("image" in args for args in commands)
    assert builder_world.transport_calls[-2][2] == 30


def test_capability_is_bound_to_each_host_and_attempt_without_global_verification_cache(builder_world):
    first = capabilities.builder()
    original = first.probe("builder-one", timeout=2)
    # The same capability can handshake another host but must not overwrite
    # the identity carried by the first attempt, even on a reused alias.
    builder_world.change(name="builder-two", daemon_id="daemon-two")
    second = first.probe("builder-two", timeout=2)
    assert original.host == "builder-one"
    assert second.host == "builder-two"
    assert original.daemon_id != second.daemon_id
    refused = first.build_supervisor(original, str(builder_world.home), FINGERPRINT)
    assert refused.returncode != 0 and "identity changed" in refused.stderr
    assert not any("build" in args for args in builder_world.commands())
    assert builder_world.transport_calls[-1] == ("builder-one", False, 30)
