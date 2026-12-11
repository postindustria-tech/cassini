"""cassini-ockg: no write-side operation proceeds without a VERIFIED daemon.

Identity roadmap step 1 (cassini-ockg). The disease this closes has
recurred at least 8 times (cassini-atty, 7o09, q3m9, kkni, lq6m, 0cz0, 3g8,
qay.24.3) with the same skeleton: cassini holds a pointer to a daemon (an env
var, a docker context file, a cached probe) and acts through the pointer
without ever asking what actually answered. `runtime.verified_daemon()` asks
the daemon for its `/info` over BOTH transports a write-side operation can take —
`docker_cli()`'s own environment, and a `pin_docker_host()`-pinned
`run_remote()` — and refuses unless they agree on ONE rootless daemon and an
answer arrived at all.

## Why the two layers of test below

`_probe_cli_transport()`/`_probe_remote_transport()` are exercised with REAL
subprocess calls against a fake `docker` on PATH (this file's `daemon_stub`
fixture) — same convention as tests/test_lifecycle.py's `docker_argv` and
tests/test_one_daemon_per_invocation.py's `off_the_box`/`_over_ssh` pair: a
real executable, real subprocess, real argv, nothing mocked inside runtime.py
itself for the parsing/plumbing this file's job is to prove.

`verified_daemon()`'s own ORCHESTRATION — agreement checking, the rootless
rule, CASSINI_EXPECTED_DAEMON, caching, refusal wording — is exercised by
patching the two probe functions directly. That is the SAME "one layer down"
convention identity.docker_socket()'s own docstring describes and
tests/conftest.py's `_default_docker_socket` fixture already applies to
`identity._resolve_docker_socket()`: the probes are proven real above, so
patching them here is not standing in for untested plumbing, it is choosing
the seam that lets a DISAGREEMENT between two transports be constructed
deterministically, without requiring a second real daemon.
"""

from __future__ import annotations

import json
import os
import subprocess

import pytest
from typer.testing import CliRunner

from cassini import identity, main, runtime
from tests.test_per_repo_facts import salesagent_repo

ROOTLESS_OPTS = json.dumps(["name=seccomp,profile=default", "name=rootless"])
ROOTFUL_OPTS = json.dumps(["name=seccomp,profile=default"])

# What a probe returns when it produced no identity, for the orchestration
# tests that patch the two probes directly.
SILENT_CLI = runtime._Unanswered(probe="the CLI probe", why="did not answer within 10s")
SILENT_REMOTE = runtime._Unanswered(probe="the pinned probe", why="did not answer within 10s")


def _reset_cache():
    runtime._VERIFIED_DAEMON = None


@pytest.fixture(autouse=True)
def _isolated_cache():
    """The real per-process cache (`_VERIFIED_DAEMON`) must not leak between
    this file's own tests — this file is the one place in the suite that
    exercises the REAL function (tests/conftest.py's `_default_verified_daemon`
    exempts it by name), so nothing else resets it for us."""
    _reset_cache()
    yield
    _reset_cache()


@pytest.fixture
def on_the_box(monkeypatch):
    """CASSINI_LOCAL=1: both transports are real LOCAL subprocesses hitting
    the same fake `docker` on PATH, with no ssh hop and no real docker context
    ever touched — the positive-control shape (cassini-ockg's live acceptance
    experiment 4)."""
    monkeypatch.setenv("CASSINI_LOCAL", "1")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("CASSINI_EXPECTED_DAEMON", raising=False)
    return monkeypatch


@pytest.fixture
def daemon_stub(tmp_path, monkeypatch):
    """A real `docker` executable on PATH that answers BOTH handshake probes:
    `docker system dial-stdio` (the CLI transport's raw `GET /info`) with an
    HTTP response, and `docker info --format ...` (the pinned run_remote()
    transport) with the rendered template.

    `reply(name, opts)` makes both answer with that identity; `fail()` makes
    both exit nonzero with a line on stderr; `hang()` makes both sleep past the
    handshake timeout; `garbage()` makes both answer with something that is
    not an identity. `client_plugins_hang()` is cassini-nwan's own shape: ONLY
    `docker info` hangs, the way it does when a CLI plugin's metadata call
    never returns, while the daemon behind `dial-stdio` answers normally.
    `context ls`/`buildx ls` always succeed unless `hang_topology(which)`
    names one of them, so refusal-message assembly (`_topology_dump()`) has
    something real to read -- and, when asked, something real to time out on.
    `slow_topology(which, seconds)` makes one of them answer, but only after
    `seconds`: what a loaded machine does to a command that reads local state.
    """
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    script = fake_bin / "docker"
    reply_file = tmp_path / "reply"
    info_json_file = tmp_path / "info.json"
    mode_file = tmp_path / "mode"
    info_mode_file = tmp_path / "info_mode"
    topology_hang_file = tmp_path / "topology_hang"
    topology_slow_file = tmp_path / "topology_slow"
    topology_slow_seconds_file = tmp_path / "topology_slow_seconds"
    mode_file.write_text("ok")
    info_mode_file.write_text("ok")
    topology_hang_file.write_text("")
    topology_slow_file.write_text("")
    topology_slow_seconds_file.write_text("0")

    def _write_reply(name: str, opts: str) -> None:
        reply_file.write_text(f"{name}|{opts}")
        info_json_file.write_text(json.dumps({"Name": name, "SecurityOptions": json.loads(opts)}))

    _write_reply("cassini-test-daemon", ROOTLESS_OPTS)
    script.write_text(
        "#!/bin/sh\n"
        f'mode="$(cat {mode_file})"\n'
        f'info_mode="$(cat {info_mode_file})"\n'
        f'topology_hang="$(cat {topology_hang_file})"\n'
        'if [ "$1 $2" = "context ls" ] || [ "$1 $2" = "buildx ls" ]; then\n'
        '  if [ "$1 $2" = "$topology_hang" ]; then sleep 30; exit 0; fi\n'
        f'  if [ "$1 $2" = "$(cat {topology_slow_file})" ]; then sleep "$(cat {topology_slow_seconds_file})"; fi\n'
        '  echo "(stub topology: $*)"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "info" ] && [ "$info_mode" = "hang" ]; then sleep 30; exit 0; fi\n'
        'if [ "$mode" = "fail" ]; then echo "stub: cannot connect to the daemon" >&2; exit 1; fi\n'
        'if [ "$mode" = "hang" ]; then sleep 30; exit 0; fi\n'
        'if [ "$mode" = "garbage" ]; then echo "stub says something that is not an identity"; exit 0; fi\n'
        'if [ "$1 $2" = "system dial-stdio" ]; then\n'
        "  printf 'HTTP/1.0 200 OK\\r\\nContent-Type: application/json\\r\\n\\r\\n'\n"
        f"  cat {info_json_file}\n"
        "  exit 0\n"
        "fi\n"
        f"cat {reply_file}\n"
        "exit 0\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")

    class Stub:
        def reply(self, name: str, *, rootless: bool = True) -> None:
            _write_reply(name, ROOTLESS_OPTS if rootless else ROOTFUL_OPTS)

        def fail(self) -> None:
            mode_file.write_text("fail")

        def hang(self) -> None:
            mode_file.write_text("hang")

        def garbage(self) -> None:
            mode_file.write_text("garbage")

        def client_plugins_hang(self) -> None:
            """Only `docker info` hangs -- it runs every CLI plugin's metadata
            command before printing anything, so one hung plugin holds it
            forever while every other docker command still answers."""
            info_mode_file.write_text("hang")

        def hang_topology(self, which: str) -> None:
            """`which` is "context ls" or "buildx ls" -- only THAT topology
            subcommand hangs past its budget in `_TOPOLOGY_TIMEOUT_S`; the
            other still answers immediately."""
            topology_hang_file.write_text(which)

        def slow_topology(self, which: str, *, seconds: float) -> None:
            """`which` is "context ls" or "buildx ls" -- THAT topology
            subcommand still answers, `seconds` late."""
            topology_slow_file.write_text(which)
            topology_slow_seconds_file.write_text(f"{seconds:g}")

    return Stub()


class TestBothTransportsAgree:
    def test_a_rootless_daemon_answering_identically_on_both_transports_succeeds(self, on_the_box, daemon_stub):
        """Live acceptance experiment 4: the positive control. An untouched
        box (here: CASSINI_LOCAL=1, one real daemon reachable both ways)
        succeeds, and both facts it reports are real."""
        daemon_stub.reply("cassini-vm")
        verified = runtime.verified_daemon()
        assert verified.name == "cassini-vm"
        assert verified.rootless is True

    def test_the_verified_answer_is_cached_within_one_process(self, on_the_box, daemon_stub, monkeypatch):
        """Checked ONCE per invocation, not on every docker-touching call —
        `_VERIFIED_DAEMON`'s own per-process amortization policy."""
        daemon_stub.reply("cassini-vm")
        calls: list[list[str]] = []
        real_run = subprocess.run

        def counting_run(argv, *a, **kw):
            calls.append(list(argv) if isinstance(argv, list) else [argv])
            return real_run(argv, *a, **kw)

        monkeypatch.setattr(subprocess, "run", counting_run)
        first = runtime.verified_daemon()
        calls_after_first = len(calls)
        second = runtime.verified_daemon()
        assert first == second
        assert calls_after_first >= 2, "the first call ran no handshake at all; this test proves nothing"
        assert len(calls) == calls_after_first, (
            "a second call re-ran the handshake instead of reusing the cached verification"
        )


class TestNoAnswerIsNeverSuccess:
    def test_a_nonzero_exit_on_both_transports_refuses(self, on_the_box, daemon_stub):
        daemon_stub.fail()
        with pytest.raises(runtime.DaemonRefused, match="exited 1"):
            runtime.verified_daemon()

    def test_a_timeout_is_a_refusal_not_a_silent_success(self, on_the_box, daemon_stub, monkeypatch):
        """cassini-ockg's own requirement: a timeout must never be treated as
        success. Bounded so this test itself stays fast."""
        monkeypatch.setattr(runtime, "_HANDSHAKE_TIMEOUT_S", 0.5)
        daemon_stub.hang()
        with pytest.raises(runtime.DaemonRefused):
            runtime.verified_daemon()


class TestAHungClientPluginDoesNotVetoTheDaemon:
    """cassini-nwan. `docker info` runs every installed CLI plugin's metadata
    command before it prints anything, with no timeout of its own. Measured
    live: Docker Desktop's `docker-ai` plugin never returned while Desktop was
    wedged, so `docker info` against a healthy REMOTE daemon gave no answer in
    45 s while `docker ps` against the same daemon took 1.5 s -- and the
    handshake refused every launch for a fault that was not the daemon's.

    The stub answers every command but `docker info` at once, so the budget
    never times a passing probe; it only bounds how long a probe that went
    back to `docker info` waits on the hung plugin before the test fails.
    It was 2 s, which a loaded machine's shell startup alone exceeded
    (cassini-01qm)."""

    _BUDGET_S = 30.0

    def test_the_cli_probe_answers_when_docker_info_itself_never_returns(self, on_the_box, daemon_stub, monkeypatch):
        monkeypatch.setattr(runtime, "_HANDSHAKE_TIMEOUT_S", self._BUDGET_S)
        daemon_stub.reply("cassini-vm")
        daemon_stub.client_plugins_hang()
        assert runtime._probe_cli_transport() == ("cassini-vm", True)

    def test_a_daemon_that_answers_is_verified_despite_the_hung_plugin(self, on_the_box, daemon_stub, monkeypatch):
        """The second transport is patched because it runs ON the box, whose
        own docker CLI is not the client's: the hung plugin is a fact about
        the machine issuing the launch, and the stub is one binary."""
        monkeypatch.setattr(runtime, "_HANDSHAKE_TIMEOUT_S", self._BUDGET_S)
        daemon_stub.reply("cassini-vm")
        daemon_stub.client_plugins_hang()
        monkeypatch.setattr(runtime, "_probe_remote_transport", lambda: ("cassini-vm", True))
        assert runtime.verified_daemon().name == "cassini-vm"


class TestARefusalSaysWhichProbeFailedAndHow:
    """cassini-nwan. A timeout, a nonzero exit, and a reply that is not an
    identity used to share one sentence ("gave no answer (timeout, or a
    nonzero/unparseable `docker info`)"). They have different causes and
    different operator actions, so each names itself and its probe."""

    def test_a_timeout_names_the_probe_and_the_budget(self, on_the_box, daemon_stub, monkeypatch):
        monkeypatch.setattr(runtime, "_HANDSHAKE_TIMEOUT_S", 0.5)
        daemon_stub.hang()
        with pytest.raises(runtime.DaemonRefused) as exc:
            runtime.verified_daemon()
        message = str(exc.value)
        assert "did not answer within 0.5s" in message
        assert "docker system dial-stdio" in message
        assert "exited" not in message.split("\n\n")[0], "a timeout was also reported as an exit"

    def test_a_nonzero_exit_carries_the_code_and_what_docker_said(self, on_the_box, daemon_stub):
        daemon_stub.fail()
        with pytest.raises(runtime.DaemonRefused) as exc:
            runtime.verified_daemon()
        message = str(exc.value)
        assert "exited 1" in message
        assert "stub: cannot connect to the daemon" in message
        assert "did not answer within" not in message, "a nonzero exit was reported as a timeout"

    def test_a_reply_that_is_not_an_identity_is_not_reported_as_silence(self, on_the_box, daemon_stub):
        daemon_stub.garbage()
        with pytest.raises(runtime.DaemonRefused) as exc:
            runtime.verified_daemon()
        message = str(exc.value)
        assert "not with a daemon identity" in message
        assert "stub says something that is not an identity" in message
        assert "did not answer within" not in message

    def test_on_the_workload_host_the_probe_of_a_machine_placement_chose_is_said_to_go_over_ssh(
        self, on_the_box, daemon_stub, monkeypatch
    ):
        """cassini-2i57.43. On the workload host, once placement pinned
        another machine, the pinned probe reaches that machine over ssh, and
        the refusal says so. It said "run locally", and ran there."""
        monkeypatch.setenv(runtime.HOST_ENV, "fleet-spot-1")
        monkeypatch.setenv(runtime.HOST_ORIGIN_ENV, "fleet-spot-1 placed by the fleet")
        daemon_stub.fail()
        real = subprocess.run
        hops: list[str] = []

        def unreachable(argv, *args, **kwargs):
            """ssh to any machine fails as ssh does for a name it cannot resolve."""
            if list(argv[:1]) == ["ssh"]:
                hops.append(argv[-2])
                return subprocess.CompletedProcess(argv, 255, "", f"ssh: Could not resolve hostname {argv[-2]}\n")
            return real(argv, *args, **kwargs)

        monkeypatch.setattr(runtime.subprocess, "run", unreachable)
        with pytest.raises(runtime.DaemonRefused) as exc:
            runtime.verified_daemon()
        message = str(exc.value)
        assert hops == ["fleet-spot-1"], hops
        assert "run over ssh to 'fleet-spot-1'" in message and "exited 255" in message, message
        assert "run locally" not in message, message


class TestRootlessIsRequired:
    def test_a_rootful_daemon_is_refused_not_degraded(self, on_the_box, daemon_stub):
        """ogvi's owner decision: rootful is a different machine, not a
        degraded mode of this one."""
        daemon_stub.reply("cassini-vm", rootless=False)
        with pytest.raises(runtime.DaemonRefused, match="rootless"):
            runtime.verified_daemon()


class TestOrchestration:
    """`verified_daemon()`'s own decision logic, exercised by patching the two
    probes it calls — see this module's docstring for why that seam."""

    @pytest.fixture(autouse=True)
    def _stub_endpoint_key(self, monkeypatch):
        # A fixed cache key so tests here don't depend on host()/on_workload_host().
        monkeypatch.setattr(runtime, "_daemon_identity_key", lambda: "test-endpoint")

    @pytest.mark.parametrize("answered", [True, False])
    def test_a_refusal_explains_a_failed_socket_probe(self, monkeypatch, request, answered):
        monkeypatch.delenv(identity.CACHE_OPT_OUT, raising=False)
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        identity.docker_socket.cache_clear()
        request.addfinalizer(identity.docker_socket.cache_clear)
        monkeypatch.setattr(runtime, "_SOCKET_RESOLVER", None)
        runtime.set_socket_resolver(identity.docker_socket, failure=identity.docker_socket_probe_failure)
        monkeypatch.setattr(
            runtime, "_run_remote", lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 255, stdout="", stderr="")
        )
        assert identity.docker_socket() == "/var/run/docker.sock"
        # Exercise the actual refusal and diagnostic assembly with pure probe
        # outcomes; topology commands are irrelevant to discovery provenance.
        monkeypatch.setattr(runtime, "_TOPOLOGY_TIMEOUT_S", {})
        monkeypatch.setattr(runtime, "_cli_transport_is_pinned_to_host", lambda: True)
        monkeypatch.setattr(runtime, "_probe_cli_transport", lambda: ("rootful", False) if answered else SILENT_CLI)
        monkeypatch.setattr(
            runtime, "_probe_remote_transport", lambda: ("rootful", False) if answered else SILENT_REMOTE
        )
        with pytest.raises(runtime.DaemonRefused) as exc:
            runtime.verified_daemon()
        message = str(exc.value)
        assert "socket probe failed: exited with status 255" in message
        assert "Using /var/run/docker.sock provisionally" in message
        assert "socket has not been confirmed" in message

    @pytest.fixture(autouse=True)
    def _a_topology_with_no_remote_builder(self, monkeypatch, tmp_path):
        """Every refusal appends `_topology_dump()`, the real CLI's `docker
        context ls` and `docker buildx ls`. `buildx ls` asks the builder of
        every context in the developer's docker config, so these tests
        reached worker-vm and worker-a-vm over ssh (cassini-2i57.33). Here
        the CLI reads an empty docker config of the test's own, and its
        DOCKER_HOST is a socket nothing listens on: the dump still runs for
        real and reaches no daemon.

        A local socket, not the tcp:// address of the `no_daemon` fixture:
        verified_daemon() takes a tcp:// DOCKER_HOST as a deliberate override
        and stops asking the pinned transport, which would change the very
        decisions these tests pin. A unix:// address is never an override
        (runtime._deliberate_daemon_override)."""
        config = tmp_path / "docker-config"
        config.mkdir()
        monkeypatch.setenv("DOCKER_CONFIG", str(config))
        monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent/cassini-no-daemon.sock")
        monkeypatch.delenv("DOCKER_CONTEXT", raising=False)

    def test_transports_naming_different_daemons_refuses_and_names_both(self, monkeypatch):
        monkeypatch.setattr(runtime, "_probe_cli_transport", lambda: ("cassini-vm", True))
        monkeypatch.setattr(runtime, "_probe_remote_transport", lambda: ("some-other-box", True))
        with pytest.raises(runtime.DaemonRefused) as exc:
            runtime.verified_daemon()
        assert "cassini-vm" in str(exc.value)
        assert "some-other-box" in str(exc.value)

    def test_one_transport_answering_and_the_other_silent_refuses(self, monkeypatch):
        """Would-be-missed: a fix that only checked "do the two names match"
        (skipped when one side is None) would vacuously pass an unreachable
        transport instead of refusing it."""
        monkeypatch.setattr(runtime, "_probe_cli_transport", lambda: ("cassini-vm", True))
        monkeypatch.setattr(runtime, "_probe_remote_transport", lambda: SILENT_REMOTE)
        with pytest.raises(runtime.DaemonRefused, match="did not answer within") as exc:
            runtime.verified_daemon()
        assert "'cassini-vm' answered" in str(exc.value), "the transport that DID answer went unreported"

    def test_a_silent_local_cli_beside_an_answering_box_blames_the_client_not_the_box(self, monkeypatch):
        """cassini-nwan's own symptom: the refusal led with the remote
        endpoint, so a fault on the issuing machine read as a box or network
        problem and the wrong machine got debugged."""
        monkeypatch.setattr(runtime, "_probe_cli_transport", lambda: SILENT_CLI)
        monkeypatch.setattr(runtime, "_probe_remote_transport", lambda: ("cassini-vm", True))
        with pytest.raises(runtime.DaemonRefused) as exc:
            runtime.verified_daemon()
        verdict = str(exc.value).split("\n\n")[0]
        assert "'cassini-vm' answered" in verdict
        assert "not in the daemon" in verdict

    def test_two_silent_transports_do_not_claim_the_daemon_is_up(self, monkeypatch):
        monkeypatch.setattr(runtime, "_probe_cli_transport", lambda: SILENT_CLI)
        monkeypatch.setattr(runtime, "_probe_remote_transport", lambda: SILENT_REMOTE)
        with pytest.raises(runtime.DaemonRefused) as exc:
            runtime.verified_daemon()
        verdict = str(exc.value).split("\n\n")[0]
        assert "answered" not in verdict
        assert "Neither transport" in verdict

    def test_expected_daemon_mismatch_refuses_even_when_both_transports_agree(self, monkeypatch):
        """The supervisor-threading half: CASSINI_EXPECTED_DAEMON is the name
        `lifecycle.start_run()` verified at launch. A container whose own
        handshake reaches a DIFFERENT (self-consistent!) daemon must still
        refuse — agreeing with itself is not the same as agreeing with the
        client (cassini-qay.24.3's shape, one hop further down)."""
        monkeypatch.setenv("CASSINI_EXPECTED_DAEMON", "cassini-vm")
        monkeypatch.setattr(runtime, "_probe_cli_transport", lambda: ("cassini-other-vm", True))
        monkeypatch.setattr(runtime, "_probe_remote_transport", lambda: ("cassini-other-vm", True))
        with pytest.raises(runtime.DaemonRefused, match="CASSINI_EXPECTED_DAEMON"):
            runtime.verified_daemon()

    def test_expected_daemon_match_succeeds(self, monkeypatch):
        monkeypatch.setenv("CASSINI_EXPECTED_DAEMON", "cassini-vm")
        monkeypatch.setattr(runtime, "_probe_cli_transport", lambda: ("cassini-vm", True))
        monkeypatch.setattr(runtime, "_probe_remote_transport", lambda: ("cassini-vm", True))
        assert runtime.verified_daemon().name == "cassini-vm"

    def test_no_expected_daemon_set_is_not_a_refusal(self, monkeypatch):
        """The ordinary client-side call: nothing set CASSINI_EXPECTED_DAEMON,
        so there is nothing to compare against."""
        monkeypatch.delenv("CASSINI_EXPECTED_DAEMON", raising=False)
        monkeypatch.setattr(runtime, "_probe_cli_transport", lambda: ("cassini-vm", True))
        monkeypatch.setattr(runtime, "_probe_remote_transport", lambda: ("cassini-vm", True))
        assert runtime.verified_daemon().name == "cassini-vm"

    def test_a_failed_handshake_is_never_cached(self, monkeypatch):
        """cassini-q3m9's lesson, applied here: caching a FAILED verification
        would make every later call in the process trust a stale refusal
        instead of retrying — the exact shape that turned a transient outage
        into a sticky misconfiguration for `ensure_context()`."""
        monkeypatch.setattr(runtime, "_probe_cli_transport", lambda: SILENT_CLI)
        monkeypatch.setattr(runtime, "_probe_remote_transport", lambda: SILENT_REMOTE)
        with pytest.raises(runtime.DaemonRefused):
            runtime.verified_daemon()

        monkeypatch.setattr(runtime, "_probe_cli_transport", lambda: ("cassini-vm", True))
        monkeypatch.setattr(runtime, "_probe_remote_transport", lambda: ("cassini-vm", True))
        assert runtime.verified_daemon().name == "cassini-vm", (
            "a call after a FAILED handshake did not retry -- the failure was cached as if it were success"
        )


class TestRefusalNamesTopology:
    def test_the_refusal_message_carries_context_ls_and_buildx_ls(self, on_the_box, daemon_stub):
        """cassini-ogvi's own requirement: an operator refused mid-launch
        must never have to reconstruct docker topology by hand."""
        daemon_stub.fail()
        with pytest.raises(runtime.DaemonRefused) as exc:
            runtime.verified_daemon()
        message = str(exc.value)
        assert "docker context ls" in message
        assert "docker buildx ls" in message

    def test_a_hung_topology_command_still_yields_a_usable_refusal_message(self, on_the_box, daemon_stub, monkeypatch):
        """cassini-od81: a refusal message is exactly the moment a caller
        least wants to wait on a possibly-slow secondary command. `buildx ls`
        hanging must not turn the refusal itself into a second, unhandled
        exception -- the refusal still fires, still carries `context ls`'s
        real output, and notes that the `buildx ls` section specifically
        timed out rather than silently vanishing or raising.

        Only the hung section's budget is shrunk, so the test need not wait
        out the real one. `context ls` keeps its own, and answers later than
        the shrunk one: a loaded machine makes it that slow, and while both
        sections shared one budget this test then failed on a section that
        did answer (cassini-2i57.42)."""
        monkeypatch.setitem(runtime._TOPOLOGY_TIMEOUT_S, "buildx ls", 0.2)
        daemon_stub.fail()
        daemon_stub.hang_topology("buildx ls")
        daemon_stub.slow_topology("context ls", seconds=0.5)
        with pytest.raises(runtime.DaemonRefused) as exc:
            runtime.verified_daemon()
        message = str(exc.value)
        assert "docker context ls" in message
        assert "(stub topology: context ls)" in message, "the un-hung section's real output must still land"
        assert "docker buildx ls" in message
        assert "timed out" in message, "the hung section must degrade to a note, not vanish or crash the call"

    def test_the_topology_is_labelled_as_diagnostic_not_as_the_probe_that_failed(
        self, on_the_box, daemon_stub, monkeypatch
    ):
        """cassini-nwan: `$ docker buildx ls (timed out after 5s)` was the most
        eye-catching line of a refusal it had no part in deciding."""
        monkeypatch.setitem(runtime._TOPOLOGY_TIMEOUT_S, "buildx ls", 0.2)
        daemon_stub.fail()
        daemon_stub.hang_topology("buildx ls")
        with pytest.raises(runtime.DaemonRefused) as exc:
            runtime.verified_daemon()
        verdict, _, topology = str(exc.value).partition("\n\n")
        assert "diagnostic only" in topology.splitlines()[0]
        assert "not the probe that decided this refusal" in topology
        assert "buildx" not in verdict


class TestParsing:
    def test_a_reply_with_no_pipe_is_not_an_identity(self):
        assert runtime._parse_daemon_identity("") is None
        assert runtime._parse_daemon_identity("garbage, no separator") is None

    def test_an_empty_name_is_not_an_identity(self):
        assert runtime._parse_daemon_identity(f"|{ROOTLESS_OPTS}") is None

    def test_rootless_is_read_from_security_options(self):
        assert runtime._parse_daemon_identity(f"cassini-vm|{ROOTLESS_OPTS}") == ("cassini-vm", True)
        assert runtime._parse_daemon_identity(f"cassini-vm|{ROOTFUL_OPTS}") == ("cassini-vm", False)

    def test_unparseable_security_options_read_as_not_rootless_not_as_a_failure(self):
        """A daemon that answered with a NAME but a template/JSON that failed
        to render is still an ANSWER -- just not a rootless one. Folding it
        into "no answer" would let a genuinely rootful daemon's broken JSON
        read as an unreachable box instead of the machine it actually is."""
        assert runtime._parse_daemon_identity("cassini-vm|not json") == ("cassini-vm", False)


class TestParsingTheInfoResponse:
    """The CLI transport's reply: the daemon's own `GET /info` response, read
    off `docker system dial-stdio`."""

    @staticmethod
    def _response(body: str, status: str = "200 OK") -> bytes:
        return f"HTTP/1.0 {status}\r\nContent-Type: application/json\r\n\r\n{body}".encode()

    def test_name_and_rootless_are_read_from_the_body(self):
        body = json.dumps({"Name": "cassini-vm", "SecurityOptions": json.loads(ROOTLESS_OPTS)})
        assert runtime._parse_info_response(self._response(body)) == ("cassini-vm", True)
        body = json.dumps({"Name": "cassini-vm", "SecurityOptions": json.loads(ROOTFUL_OPTS)})
        assert runtime._parse_info_response(self._response(body)) == ("cassini-vm", False)

    def test_a_null_body_is_not_an_identity(self):
        """Measured live against a real 29.7.2 daemon: closing the request
        stream before the reply arrives gets `200 OK` with the body `null`,
        because the daemon cancels the request it was still answering. A 200
        alone is therefore not an answer."""
        assert runtime._parse_info_response(self._response("null\n")) is None

    def test_an_error_status_is_not_an_identity(self):
        body = json.dumps({"Name": "cassini-vm", "SecurityOptions": []})
        assert runtime._parse_info_response(self._response(body, status="500 Internal Server Error")) is None

    def test_a_reply_that_is_not_http_is_not_an_identity(self):
        assert runtime._parse_info_response(b"") is None
        assert runtime._parse_info_response(b"not an http response") is None

    def test_a_missing_name_is_not_an_identity(self):
        assert runtime._parse_info_response(self._response(json.dumps({"SecurityOptions": []}))) is None


class TestPrimeStaysNetworkFree:
    """`verified_daemon()` is lazy, at the first daemon-touching call of a
    WRITE-side operation -- `cassini prime` must reach no network at all
    (this module's own docstring already claims "cheap, offline, no ssh").
    Proven here rather than assumed: a fake `verified_daemon` that RAISES if
    called at all, wired through `main.prime()`'s own real CLI entry point in
    a repo that genuinely fires the primer."""

    def test_prime_never_calls_verified_daemon(self, tmp_path, monkeypatch):
        def _boom():
            raise AssertionError("cassini prime touched the daemon handshake -- it must stay network-free")

        monkeypatch.setattr(runtime, "verified_daemon", _boom)
        monkeypatch.chdir(salesagent_repo(tmp_path))
        result = CliRunner().invoke(main.app, ["prime"])
        assert result.exit_code == 0
        assert "CI-offload available" in result.output, "the primer did not fire; this test proves nothing"
