"""The invariants that used to live behind `ensure_context()`'s cache, carried
forward against the direct-DOCKER_HOST derivation that replaced it.

Identity roadmap step 2 (cassini-i388)
deletes `ensure_context()`, `_prune_self_referential_context()`,
`_CONTEXT_READY`, `context_name()`, and the context-to-socket translation
`remote_docker_host()` used to do -- the docker context files under
`~/.docker/contexts` were cassini's only PERSISTENT addressing state, and
persistence is exactly what rotted across cassini-7o09 (a half-deleted
`meta.json`), cassini-q3m9 (a failed repair cached as ready, this file's own
former subject), cassini-lq6m (a failed probe persisted as a confident
answer), and cassini-79hj (a leaked self-referential context). Deleting the
persistent state deletes the substrate those bugs lived in.

This file used to prove `ensure_context()`'s own cache-correctness (keyed on
(name, endpoint, reading), never caching a failed repair as ready). There is
no longer a cache to prove correct -- `docker_env()`'s off-box branch now
calls `_box_docker_endpoint()` fresh on every invocation, so a stale or
wrong-shape endpoint cannot outlive the process the way a wrong context write
used to outlive it on disk. What survives, in a NEW form appropriate to a
stateless derivation:

  - cassini-ii3's invariant ("the cache key must cover everything it
    writes") becomes "there is nothing to key wrong, because there is no
    cache" -- proven below by showing a resolver whose answer changes
    between two calls is reflected on the VERY NEXT call, not eventually.
  - cassini-q3m9's invariant ("a failed repair is never cached as ready")
    becomes "a failed derivation is never remembered as anything, success or
    failure, because nothing here remembers at all" -- proven below, and
    also inherited by `runtime.verified_daemon()`'s own `_VERIFIED_DAEMON`
    cache (tests/test_verified_daemon.py::TestOrchestration
    ::test_a_failed_handshake_is_never_cached), which is the one caching
    layer identity roadmap step 1 left in this module's write path.
  - cassini-79hj/cassini-7o09's invariant ("no context lingers on disk to
    leak or half-delete") becomes "no `docker context` subprocess call is
    ever made at all" -- proven below by spying on subprocess.run across
    many docker_env() calls, on and off the workload host, with a resolver
    that keeps changing its answer.
"""

from __future__ import annotations

import subprocess

import pytest

from cassini import runtime


@pytest.fixture(autouse=True)
def _fixed_host(monkeypatch):
    """Every test below cares about the SOCKET half of the endpoint, not
    which box REMOTE_TEST_HOST happens to name in this environment."""
    monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)


class TestNoPersistentAddressingStateSurvivesBetweenCalls:
    """cassini-ii3's invariant, inherited: a resolver whose answer changes
    must be reflected immediately, because there is no cache to go stale in
    the first place -- not because a cache key was widened to cover it.
    """

    def test_a_changed_resolver_answer_is_reflected_on_the_very_next_call(self, monkeypatch):
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: "maintainers-mbp.local")
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        resolved = {"sock": "/var/run/docker.sock"}
        monkeypatch.setattr(runtime, "_SOCKET_RESOLVER", lambda: resolved["sock"])

        first = runtime.docker_env()["DOCKER_HOST"]
        assert first == f"ssh://{runtime.host()}", (
            f"the first, rootful resolution should not embed a rootless socket path: {first}"
        )

        # The daemon flips (or a poisoned resolver cache gets corrected)
        # mid-process -- no `_CONTEXT_READY`-shaped key to invalidate, so this
        # must simply be true of the very next call.
        resolved["sock"] = "/run/user/1000/docker.sock"

        second = runtime.docker_env()["DOCKER_HOST"]
        assert second == f"ssh://{runtime.host()}/run/user/1000/docker.sock", (
            f"docker_env() did not reflect the resolver's new answer on the next call: {second}"
        )

    def test_an_unchanged_resolver_answer_still_derives_the_same_endpoint(self, monkeypatch):
        """Not a caching claim -- there is no cache -- but the derivation
        itself must be a pure function of the resolver's current answer, not
        of how many times it has been called before."""
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: "maintainers-mbp.local")
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        monkeypatch.setattr(runtime, "_SOCKET_RESOLVER", lambda: "/run/user/1000/docker.sock")

        answers = {runtime.docker_env()["DOCKER_HOST"] for _ in range(5)}

        assert answers == {f"ssh://{runtime.host()}/run/user/1000/docker.sock"}


class TestAFailedDerivationIsNeverRememberedAsAnything:
    """cassini-q3m9's invariant, inherited: `ensure_context()` used to cache
    a FAILED repair as if it had succeeded, so every later `docker_cli()`
    call in the process trusted a context that was never actually
    provisioned. The direct derivation has no success/failure outcome to
    cache at all -- `_box_docker_endpoint()` is a pure string computation
    from whatever the resolver answers right now, so a resolver that fails
    once and then recovers is trusted immediately on the call where it
    recovers, and a resolver that degrades after succeeding is reflected
    immediately too. Neither a remembered failure nor a remembered success
    can outlive the call that produced it, because nothing outlives a call.
    """

    def test_a_resolver_that_raises_does_not_poison_a_later_successful_call(self, monkeypatch):
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: "maintainers-mbp.local")
        monkeypatch.delenv("DOCKER_HOST", raising=False)

        def _boom():
            raise RuntimeError("ssh refused (the box mid-reboot)")

        monkeypatch.setattr(runtime, "_SOCKET_RESOLVER", _boom)

        with pytest.raises(RuntimeError, match="ssh refused"):
            runtime.docker_env()

        # The box comes back. Nothing about the failed call above is
        # remembered against this one -- there is no `_CONTEXT_READY`-shaped
        # global left to hold a stale refusal or a stale guess.
        monkeypatch.setattr(runtime, "_SOCKET_RESOLVER", lambda: "/run/user/1000/docker.sock")

        recovered = runtime.docker_env()["DOCKER_HOST"]
        assert recovered == f"ssh://{runtime.host()}/run/user/1000/docker.sock", (
            "a prior failed derivation left something behind that corrupted the next, successful one"
        )


class TestNoDockerContextSubprocessIsEverInvoked:
    """cassini-79hj/cassini-7o09's invariant, inherited: nothing here can
    leak a `cassini-<host>` context or half-delete one, because nothing here
    ever shells out to `docker context ...` at all -- proven by spying on
    every subprocess call `docker_env()` makes, on and off the workload
    host, across a resolver that keeps changing its answer (the exact
    scenario cassini-79hj's leaked context and cassini-q3m9's failed repair
    both needed a `docker context create/update` call to even happen).
    """

    def test_off_the_workload_host(self, monkeypatch):
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: "maintainers-mbp.local")
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        calls: list[list[str]] = []
        real_run = subprocess.run

        def spy(argv, *a, **kw):
            calls.append(list(argv) if isinstance(argv, list) else [argv])
            if isinstance(argv, list) and argv[:1] == ["docker"]:
                # Nothing here should ever construct a real `docker context`
                # invocation to begin with -- if it does, fail loudly rather
                # than actually shelling out in a unit test.
                raise AssertionError(f"docker_env() shelled out to docker: {argv}")
            return real_run(argv, *a, **kw)

        monkeypatch.setattr(runtime.subprocess, "run", spy)

        for sock in ("/var/run/docker.sock", "/run/user/1000/docker.sock", "/var/run/docker.sock"):
            monkeypatch.setattr(runtime, "_SOCKET_RESOLVER", lambda sock=sock: sock)
            runtime.docker_env()

        context_calls = [c for c in calls if c[:2] == ["docker", "context"]]
        assert context_calls == [], f"docker_env() shelled out to `docker context`: {context_calls}"

    def test_on_the_workload_host(self, monkeypatch):
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: runtime.WORKLOAD_HOSTNAME)
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        calls: list[list[str]] = []
        real_run = subprocess.run

        def spy(argv, *a, **kw):
            calls.append(list(argv) if isinstance(argv, list) else [argv])
            if isinstance(argv, list) and argv[:1] == ["docker"]:
                raise AssertionError(f"docker_env() shelled out to docker: {argv}")
            return real_run(argv, *a, **kw)

        monkeypatch.setattr(runtime.subprocess, "run", spy)

        for _ in range(3):
            runtime.docker_env()

        assert calls == [], f"docker_env() on the workload host made subprocess calls at all: {calls}"
