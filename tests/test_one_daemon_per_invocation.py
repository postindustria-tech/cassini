"""Every read in one invocation must describe the SAME daemon.

cassini-3g8. `cassini stats` builds its panel from two transports:
`state.poll_with()` goes through `runtime.run_remote()`, which under
CASSINI_LOCAL=1 is a plain `bash -c` inheriting the real environment;
`state.system_df()` goes through `runtime.docker_cli()`, which builds its
environment from `runtime.docker_env()`. Those two disagree about a `tcp://`
DOCKER_HOST, so one panel rendered 20 runs from one daemon beside a cache table
from another, presented as one box.

This is the shape cassini-qay.24.3 already cost this project once — "half the
ownership picture pointed at rootful while the stack it orchestrated ran
rootless on the other daemon, and neither half could see what the other
created". Here it is one layer up, in the panel a human reads to decide whether
the box is healthy.
"""

from __future__ import annotations

import contextlib
import subprocess

import pytest

from cassini import daemon, identity, images, runtime, state
from tests import capabilities

_REAL_RUN = subprocess.run
# Captured at import, BEFORE conftest's autouse fixture stubs the probe out —
# the recursion guard below has to exercise the real resolver, not a lambda.
_REAL_RESOLVE = identity._resolve_docker_socket

LOCAL_SOCKET = "unix:///var/run/docker.sock"


@pytest.fixture
def on_the_box(monkeypatch):
    """CASSINI_LOCAL=1 — the workload host, where run_remote is a local shell."""
    monkeypatch.setenv("CASSINI_LOCAL", "1")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    return monkeypatch


class TestBothTransportsResolveTheSameDaemon:
    def test_a_tcp_docker_host_survives_into_the_cli_environment(self, on_the_box):
        """The bug, at its narrowest.

        run_remote inherits this address; docker_cli must not silently drop it,
        or the two halves of one reading land on different daemons.
        """
        on_the_box.setenv("DOCKER_HOST", "tcp://127.0.0.1:23751")
        assert runtime.docker_env().get("DOCKER_HOST") == "tcp://127.0.0.1:23751", (
            "docker_cli's environment dropped a deliberately set tcp:// address that run_remote "
            "keeps — the two transports now describe different daemons (cassini-3g8)"
        )

    def test_an_explicit_local_socket_still_survives(self, on_the_box):
        """Unchanged behaviour, and the reason the branch exists at all: a
        rootless supervisor is launched with -e DOCKER_HOST=unix:///run/user/...
        precisely because docker's compiled-in default is not there
        (cassini-dh6)."""
        on_the_box.setenv("DOCKER_HOST", "unix:///run/user/1003/docker.sock")
        assert runtime.docker_env().get("DOCKER_HOST") == "unix:///run/user/1003/docker.sock"

    def test_an_inherited_ssh_hop_is_still_dropped(self, on_the_box):
        """The one address this branch genuinely never wants, and the only one
        its own comment says it drops. On the box, an ssh:// value can only have
        been inherited from the Mac that launched the process — it would send
        the box's own docker calls back out over the network to itself."""
        on_the_box.setenv("DOCKER_HOST", "ssh://worker-vm")
        assert "DOCKER_HOST" not in runtime.docker_env(), "an inherited ssh:// hop reached the box's own docker calls"

    def test_nothing_is_invented_when_nothing_was_set(self, on_the_box):
        """The negative case: a fix that simply stopped popping anything would
        pass the tests above while also passing through junk. With no address
        declared, docker's own default is what 'local' means."""
        on_the_box.delenv("DOCKER_HOST", raising=False)
        assert "DOCKER_HOST" not in runtime.docker_env()

    @pytest.mark.parametrize("scheme", ["tcp://127.0.0.1:2375", "npipe:////./pipe/docker_engine"])
    def test_every_deliberately_set_scheme_survives(self, on_the_box, scheme):
        """Would-be-missed: a fix that special-cased tcp:// alone would leave
        the next scheme falling through the same gap. The rule is about
        PROVENANCE — ssh:// is the only value that arrives by inheritance — not
        about enumerating the schemes that happen to exist today."""
        on_the_box.setenv("DOCKER_HOST", scheme)
        assert runtime.docker_env().get("DOCKER_HOST") == scheme


ROOTLESS_SOCKET = "/run/user/1003/docker.sock"


class TestBothTransportsResolveTheSameDaemonFromTheMac:
    """The sibling direction the class above never covered — and the one that broke.

    Every test above is scoped to `on_the_box` (CASSINI_LOCAL=1), where
    `run_remote` is a plain `bash -c` and BOTH transports read the same ambient
    environment, so the invariant holds almost by accident. Off the box it does
    not hold at all: `run_remote` becomes `ssh host "…"`, which carries no
    docker addressing whatsoever and lands on whatever context the box's ssh
    user happens to have active, while `docker_cli` goes through `docker_env()`
    and names cassini's OWN resolved socket. The two agree only by coincidence.

    cassini-atty is that coincidence failing. `ensure_image` asks `docker_cli`
    whether the image exists and then BUILDS it over `run_remote`, so the build
    lands on one daemon and every later lookup asks the other. Reproduced live
    on worker-vm: the build prints `naming to docker.io/library/<image>:latest
    done`, and the very next `docker run` prints `Unable to find image
    '<image>:latest' locally` / `pull access denied … repository does not
    exist` — byte-for-byte the reported transcript. It also explains "every run
    rebuilds": the have-check and the build look at different daemons, so the
    cache can never hit.

    `set_socket_resolver`'s own docstring claims "every one of cassini's own
    docker calls goes through docker_cli() … all agree on one daemon by
    construction, not by every call site remembering to ask the same question".
    That claim is false for the `run_remote` transport, which carries exactly
    two docker commands: `ensure_image`'s build and the poll (both in
    `daemon.py` now: `Mutator.build_on_box()` and `Observer.poll()`).
    (`top._HOST_PROBE` and `lifecycle.active_wids`'s probe ride the same
    transport but read /proc and run `find` — they name no daemon because they
    ask nothing of one.)

    These assert the pin's EFFECT, not its presence. A `DOCKER_HOST=… ` prefix
    binds only to the FIRST command in a chain, and the build's command is
    `cd {dest} && … docker compose build` — so a prefix-form "fix" is a no-op at
    the exact site this bug was reported from, while still putting the socket
    string in the command where a substring assertion would find it. So each
    test runs the composed command through a real shell with `docker` replaced
    by a stub that reports the address it was actually given.
    """

    @pytest.fixture
    def off_the_box(self, monkeypatch):
        """The Mac — where run_remote is `ssh host "…"` and the daemon is remote."""
        monkeypatch.setenv("CASSINI_LOCAL", "0")
        monkeypatch.setenv("REMOTE_TEST_HOST", "box.test")
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        monkeypatch.setattr(runtime, "_SOCKET_RESOLVER", lambda: ROOTLESS_SOCKET)
        return monkeypatch

    @staticmethod
    def _over_ssh(monkeypatch) -> list[str]:
        """Capture the command string each `ssh host "…"` actually carries."""
        sent: list[str] = []

        def fake_run(argv, **kwargs):
            if isinstance(argv, list) and argv and argv[0] == "ssh":
                sent.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(runtime.subprocess, "run", fake_run)
        return sent

    @staticmethod
    def _daemon_the_shell_uses(command: str, tmp_path) -> str:
        """Run `command` through a real shell whose `docker` is a stub that
        records the DOCKER_HOST it was handed. Returns the first address seen,
        or "" if docker was reached with none — which is the bug."""
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir(exist_ok=True)
        seen = tmp_path / "seen"
        stub = bin_dir / "docker"
        stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$DOCKER_HOST" >> {seen}\nexit 0\n')
        stub.chmod(0o755)
        _REAL_RUN(
            ["bash", "-c", command],
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
            capture_output=True,
        )
        if not seen.exists():
            raise AssertionError(f"the stub docker was never reached by: {command!r}")
        return seen.read_text().splitlines()[0].strip()

    def test_the_build_lands_on_the_daemon_the_image_is_looked_up_on(self, off_the_box, monkeypatch, tmp_path):
        """cassini-atty at its narrowest, at the bug's own call site.

        `ensure_image` is the one place cassini creates an image, and it is
        split across both transports by necessity — a build context resolves
        CLIENT-side, so the build cannot go through `docker_cli`. That makes
        naming the daemon explicitly the only thing that can keep the two
        halves on the same machine.
        """

        def _fake_cli(*a, **k):
            return subprocess.CompletedProcess([], 1, "", "")

        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        sent = self._over_ssh(monkeypatch)

        # cassini-unhj (identity roadmap step 4): `docker_cli` is stubbed to
        # ALWAYS fail here (rc=1), by design — this test's own point is the
        # SSH-routed build command, not the daemon confirm step — so
        # `ensure_image()` now refuses at its own new confirm-what-landed
        # site (a bare, always-failing `docker_cli` cannot confirm anything
        # ever built), rather than returning quietly. The build itself has
        # already run (over `run_remote`/ssh, captured in `sent` below) by
        # the time this raises, so the assertions on it are unaffected.
        with pytest.raises(RuntimeError, match="does not actually have"):
            images.ensure_image(capabilities.observer(), capabilities.mutator(), "sa-0c74d963", str(tmp_path))

        build = [c for c in sent if "docker compose" in c and "build" in c]
        assert build, f"ensure_image sent no build over ssh; saw {sent!r}"
        assert self._daemon_the_shell_uses(build[0], tmp_path) == f"unix://{ROOTLESS_SOCKET}", (
            "the build cassini issues does not reach docker with the daemon cassini's own image "
            "lookup uses, so it lands on whatever context the box's ssh user has active. Build "
            f"succeeds, image invisible (cassini-atty). Sent: {build[0]!r}"
        )

    def test_the_poll_reads_the_daemon_the_runs_were_launched_on(self, off_the_box, monkeypatch, tmp_path):
        """The same split, one layer up, in the reading a human trusts.

        The poll (`Observer.poll()`) is `docker ps -aq` + `docker inspect`
        over `run_remote`, while every container it describes was created
        through `daemon._cli`. Unpinned, `cassini status` can enumerate a daemon that
        never ran any of this — cassini-3g8's exact shape, and the reason this
        file exists.
        """
        sent = self._over_ssh(monkeypatch)

        # The stubbed reply is empty, and state's own unreachable-box guard
        # (cassini-k5f) correctly refuses to parse that into an idle box. What
        # this test is about happened BEFORE that refusal: the command that went
        # over the wire, and which daemon it reaches.
        with contextlib.suppress(RuntimeError):
            state.list_runs(capabilities.observer())

        polls = [c for c in sent if "docker ps -aq" in c]
        assert polls, f"list_runs sent no poll over ssh; saw {sent!r}"
        assert self._daemon_the_shell_uses(polls[0], tmp_path) == f"unix://{ROOTLESS_SOCKET}", (
            "the poll does not reach docker with the daemon its runs were launched on, so "
            f"`cassini status` can describe a different machine's work. Sent: {polls[0]!r}"
        )

    def test_a_prefix_form_pin_does_not_count(self, off_the_box, tmp_path):
        """Would-be-missed. `VAR=x cmd` binds only to the FIRST command in a
        chain, and the build's command is `cd … && … docker compose build`.
        Measured: `sh -c 'VAR=p cd /tmp && echo $VAR'` prints nothing. A fix
        written that way puts the socket in the command string — where a naive
        substring assertion finds it — while docker still receives no address.
        This test exists so that fix cannot pass."""
        prefixed = f"DOCKER_HOST=unix://{ROOTLESS_SOCKET} cd {tmp_path} && docker compose build tests"
        assert self._daemon_the_shell_uses(prefixed, tmp_path) == "", (
            "a prefix-form assignment reached docker through a && chain — if that is now true, "
            "this test's premise is wrong and the export-form requirement should be revisited"
        )

    def test_a_deliberately_set_address_is_honoured_by_BOTH_transports(self, off_the_box, tmp_path):
        """The inverted split. `docker_env()` deliberately KEEPS a caller's
        tcp:// address (cassini-3g8's own fix, guarded above). If the remote
        transport pinned to the resolver's socket independently, the two would
        disagree again — the same bug wearing the fix's clothes."""
        off_the_box.setenv("DOCKER_HOST", "tcp://127.0.0.1:23751")
        assert runtime.docker_env().get("DOCKER_HOST") == "tcp://127.0.0.1:23751"
        assert self._daemon_the_shell_uses(runtime.pin_docker_host(f"cd {tmp_path} && docker ps"), tmp_path) == (
            "tcp://127.0.0.1:23751"
        ), "the remote transport ignored a deliberately set address that docker_cli honours"

    def test_the_resolver_s_own_probe_is_not_pinned(self, off_the_box, monkeypatch):
        """Recursion guard. `identity._resolve_docker_socket()` IS the resolver
        and asks the box over this very transport. Pinning that call makes the
        pin call the resolver call the pin. Not remembered — tested."""
        monkeypatch.setattr(identity, "_resolve_docker_socket", _REAL_RESOLVE)
        monkeypatch.setattr(runtime, "_SOCKET_RESOLVER", identity.docker_socket)
        sent = self._over_ssh(monkeypatch)
        identity._resolve_docker_socket()
        assert sent, "the socket probe sent nothing"
        assert "DOCKER_HOST" not in sent[0], (
            f"the resolver's own probe was pinned, which recurses through the resolver: {sent[0]!r}"
        )
