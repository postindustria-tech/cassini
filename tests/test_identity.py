"""identity.py — the docker socket path, on the machine docker runs on.

docker_socket() is the resolver every docker_cli() call in the codebase
goes through (via runtime.set_socket_resolver -> _box_docker_endpoint() ->
docker_env()), so a crash here takes down every docker-touching command, not
just one caller.
"""

from __future__ import annotations

import os
import shlex
import socket
import subprocess
import tempfile
from types import SimpleNamespace

import pytest

from cassini import identity, runtime


@pytest.fixture(autouse=True)
def _clear_docker_socket_cache():
    """docker_socket() keeps discovery state behind a private lru_cache, so
    it must be cleared before AND after each test. Without this,
    whichever test in this module runs second under pytest-randomly sees the
    first test's cached value, since both monkeypatch run_remote differently
    and assert different results. Same leak class this codebase already hit
    once with ci_group_id's cache (960fe0782171dedb79ba7df26757ee0a75f72da1)."""
    identity.docker_socket.cache_clear()
    yield
    identity.docker_socket.cache_clear()


class TestDockerSocketSurvivesAnUnreachableBox:
    """cassini-qay.33: docker_socket()'s probe called run_remote with the
    default check=True, so an unreachable box (ssh exits 255) raised an
    uncaught CalledProcessError straight through main.py's Typer dispatch —
    reproduced live via both `cassini reap` and `cassini stats --once` with
    REMOTE_TEST_HOST pointed at a nonexistent host.

    top.py's host_stats() already answers the same class of question (a raw
    ssh probe against a box that might be gone) via
    runtime.run_remote(_HOST_PROBE, check=False) and degrades to a
    zeroed-out HostStats rather than raising. docker_socket() now mirrors
    that shape.
    """

    def test_an_unreachable_box_does_not_raise(self, monkeypatch):
        def boom(cmd, *, check=True, **kwargs):
            if check:
                raise subprocess.CalledProcessError(255, cmd, stderr="ssh: Could not resolve hostname")
            return subprocess.CompletedProcess(cmd, 255, stdout="", stderr="ssh: Could not resolve hostname")

        monkeypatch.setattr(runtime, "_run_remote", boom)
        assert identity.docker_socket() == "/var/run/docker.sock"

    def test_a_reachable_box_still_returns_its_real_probed_socket(self, monkeypatch):
        """The fix must only widen the failure path — a genuine reply from a
        reachable box is still trusted exactly as before."""

        def ok(cmd, *, check=True, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout="/run/user/1000/docker.sock\n", stderr="")

        monkeypatch.setattr(runtime, "_run_remote", ok)
        assert identity.docker_socket() == "/run/user/1000/docker.sock"


class TestTheCacheIsRealAndIsOffForTheSuite:
    """The optimisation is worth keeping, so it gets asserted rather than assumed.

    cassini-5qh's fix could have been "delete the cache", which would have made
    the suite deterministic by removing a real production win — start_run()
    resolves this socket twice, once via docker_env()'s own derivation and once
    directly, and each miss is an SSH round trip to the box. So the cache stays, the SUITE
    runs without it, and both halves of that sentence are tested here. Without
    the second test the switch could silently stop being applied and every other
    test in this repo would go back to depending on its neighbours.
    """

    def _counting_probe(self, monkeypatch, calls):
        def probe(cmd, *, check=True, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="/run/user/1000/docker.sock\n", stderr="")

        monkeypatch.setattr(runtime, "_run_remote", probe)

    def test_with_the_cache_on_two_calls_cost_one_probe(self, monkeypatch):
        monkeypatch.delenv(identity.CACHE_OPT_OUT, raising=False)
        identity.docker_socket.cache_clear()
        calls: list[str] = []
        self._counting_probe(monkeypatch, calls)

        assert identity.docker_socket() == "/run/user/1000/docker.sock"
        assert identity.docker_socket() == "/run/user/1000/docker.sock"
        assert len(calls) == 1, f"the cache stopped caching: {len(calls)} probes for two calls"

    def test_with_the_cache_off_every_call_re_probes(self, monkeypatch):
        """The switch has to actually switch. A no-op opt-out would leave the
        suite order-dependent while every test here still went green."""
        monkeypatch.setenv(identity.CACHE_OPT_OUT, "1")
        identity.docker_socket.cache_clear()
        calls: list[str] = []
        self._counting_probe(monkeypatch, calls)

        identity.docker_socket()
        identity.docker_socket()
        assert len(calls) == 2, f"the opt-out did not bypass the cache: {len(calls)} probes for two calls"

    def test_the_suite_is_actually_running_with_the_cache_off(self):
        """Guards tests/conftest.py's pytest_configure, which is the thing that
        makes every OTHER test in this repo order-independent. If that hook is
        removed or renamed, this is the test that says so — and it is the only
        one that can, because the symptom everywhere else is intermittent."""
        assert os.environ.get(identity.CACHE_OPT_OUT), (
            "tests/conftest.py::pytest_configure is no longer disabling the docker_socket cache; "
            "the suite is order-dependent again (cassini-5qh)"
        )

    def test_a_stale_cached_value_cannot_outlive_the_environment_that_produced_it(self, monkeypatch):
        """The bug itself, at unit level: DOCKER_HOST changes, the answer must
        change with it. Under the cache this returned the first value forever,
        which is how a supervisor got launched mounting another machine's socket."""
        monkeypatch.setenv("DOCKER_HOST", "unix:///run/user/1003/docker.sock")
        assert identity.docker_socket() == "/run/user/1003/docker.sock"

        monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
        assert identity.docker_socket() == "/var/run/docker.sock", (
            "docker_socket() answered with a socket resolved under a DOCKER_HOST that is no longer set"
        )


class TestFailedDiscoveryIsRetried:
    @pytest.mark.parametrize("failure", ["timeout", "nonzero", "empty"])
    def test_a_failed_probe_recovers_in_the_same_process(self, monkeypatch, failure):
        monkeypatch.delenv(identity.CACHE_OPT_OUT, raising=False)
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        now = [100.0]
        monkeypatch.setattr(identity, "time", SimpleNamespace(monotonic=lambda: now[0]), raising=False)
        calls = []

        def probe(cmd, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                now[0] += 30.0  # A slow failure still gets a floor after it ends.
                if failure == "timeout":
                    raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
                return subprocess.CompletedProcess(cmd, 255 if failure == "nonzero" else 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="/run/user/1003/docker.sock\n", stderr="")

        monkeypatch.setattr(runtime, "_run_remote", probe)
        assert identity.docker_socket() == "/var/run/docker.sock"
        assert identity.docker_socket_probe_failure() is not None
        # A burst of polls on a dark box does not issue a burst of SSH probes.
        for _ in range(10):
            assert identity.docker_socket() == "/var/run/docker.sock"
        assert len(calls) == 1
        now[0] += 1.0  # The production retry floor: one second after a failed probe.
        assert identity.docker_socket() == "/run/user/1003/docker.sock"
        assert identity.docker_socket_probe_failure() is None
        assert identity.docker_socket() == "/run/user/1003/docker.sock"
        assert len(calls) == 2
        assert all(call["timeout"] == identity.SOCKET_PROBE_TIMEOUT_S for call in calls)

    def test_a_confirmed_rootful_answer_is_cached(self, monkeypatch):
        monkeypatch.delenv(identity.CACHE_OPT_OUT, raising=False)
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        calls = []

        def probe(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="/var/run/docker.sock\n", stderr="")

        monkeypatch.setattr(runtime, "_run_remote", probe)
        assert identity.docker_socket() == "/var/run/docker.sock"
        assert identity.docker_socket() == "/var/run/docker.sock"
        assert len(calls) == 1

    def test_repeated_failures_keep_a_floor_and_cache_clear_resets_it(self, monkeypatch):
        monkeypatch.delenv(identity.CACHE_OPT_OUT, raising=False)
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        now = [100.0]
        monkeypatch.setattr(identity, "time", SimpleNamespace(monotonic=lambda: now[0]))
        calls = []

        def probe(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 255, stdout="", stderr="")

        monkeypatch.setattr(runtime, "_run_remote", probe)
        for expected in range(1, 4):
            assert identity.docker_socket() == "/var/run/docker.sock"
            assert len(calls) == expected
            now[0] += 0.9
            assert identity.docker_socket() == "/var/run/docker.sock"
            assert len(calls) == expected
            now[0] = 100.0 + expected
        identity.docker_socket.cache_clear()
        assert identity.docker_socket_probe_failure() is None
        assert identity.docker_socket() == "/var/run/docker.sock"
        assert len(calls) == 4

    def test_explicit_socket_overrides_an_existing_cached_answer(self, monkeypatch):
        monkeypatch.delenv(identity.CACHE_OPT_OUT, raising=False)
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        monkeypatch.setattr(
            runtime, "_run_remote", lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout="/one.sock\n")
        )
        assert identity.docker_socket() == "/one.sock"
        monkeypatch.setenv("DOCKER_HOST", "unix:///explicit.sock")
        assert identity.docker_socket() == "/explicit.sock"

    def test_a_different_host_does_not_inherit_the_previous_answer(self, monkeypatch):
        monkeypatch.delenv(identity.CACHE_OPT_OUT, raising=False)
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        replies = iter(["/one.sock\n", "/two.sock\n"])
        monkeypatch.setattr(
            runtime, "_run_remote", lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout=next(replies))
        )
        monkeypatch.setenv("REMOTE_TEST_HOST", "one.invalid")
        assert identity.docker_socket() == "/one.sock"
        monkeypatch.setenv("REMOTE_TEST_HOST", "two.invalid")
        assert identity.docker_socket() == "/two.sock"

    def test_a_real_timed_out_shell_then_discovers_a_real_socket(self, monkeypatch, tmp_path):
        """Use the production run_remote and shell probe, with no Docker double.

        BASH_ENV stalls only the first bash in an exec'd sleep, so the real
        subprocess timeout kills it without leaving a child. The next shell
        runs the unchanged socket probe against an actual AF_UNIX socket.
        """
        monkeypatch.delenv(identity.CACHE_OPT_OUT, raising=False)
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        monkeypatch.delenv("CASSINI_HOST_RESOLVED", raising=False)
        now = [100.0]
        monkeypatch.setattr(identity, "time", SimpleNamespace(monotonic=lambda: now[0]))
        monkeypatch.setattr(identity, "probe_box_socket", runtime.probe_box_socket)
        marker = tmp_path / "first-shell-started"
        startup = tmp_path / "bash-startup"
        startup.write_text(
            f"if [ ! -e {shlex.quote(str(marker))} ]; then\n  touch {shlex.quote(str(marker))}\n  exec sleep 30\nfi\n"
        )
        monkeypatch.setenv("BASH_ENV", str(startup))
        # macOS Unix-domain socket paths have a short length limit.
        with tempfile.TemporaryDirectory(prefix="d6ar-", dir="/tmp") as socket_dir:
            monkeypatch.setenv("XDG_RUNTIME_DIR", socket_dir)
            with socket.socket(socket.AF_UNIX) as daemon_socket:
                path = f"{socket_dir}/docker.sock"
                daemon_socket.bind(path)
                daemon_socket.listen(1)
                assert identity.docker_socket() == "/var/run/docker.sock"
                assert marker.exists(), "the real child must have reached its first shell startup"
                assert identity.docker_socket_probe_failure() == f"timed out after {identity.SOCKET_PROBE_TIMEOUT_S:g}s"
                now[0] += 1.0
                assert identity.docker_socket() == path
                assert identity.docker_socket_probe_failure() is None
                # The confirmed answer survives disappearance of the socket.
                os.unlink(path)
                assert identity.docker_socket() == path
